#!/usr/bin/env bash
# REQ-574 phase A (confirmed 2026-11-06): app.testrobin.ai behind TestRobin's own CloudFront
# distribution, with AWS WAF and Shield Standard, in front of the existing load balancer.
#   (no argument)  builds and checks the edge: the certificate (us-east-1), the origin secret (SSM),
#                  the web ACL with its seven rules and its log, the distribution with its log.
#                  It checks the app through the distribution before any DNS change and changes
#                  nothing users reach. Safe to repeat.
#   --switch       when approved: app.testrobin.ai moves to the distribution; then the load balancer
#                  answers only the distribution (a secret origin header, and CloudFront's addresses
#                  only); then the distribution goes onto the flat-rate Pro plan.
#   --block        after the count-mode review (at least 3 days of logs): the rules block.
#   --back         the way back: the load balancer accepts direct requests again, then
#                  app.testrobin.ai points at it again. The distribution, the web ACL and the plan
#                  stay (cancel the plan in the CloudFront console if they are not wanted).
#   --without-wake builds as without an argument, but leaves the /_wake* route out and then deletes its origin
#                  access control: the way back of make setup-wake ARGS=--remove (REQ-594 step 3).
#   --status       only reads.
#   --to-origin, --to-alb [--id <id>], --to-alb --retry --id <id>, --to-alb --without-owner <id|new> --approved '<ref>',
#   --cancel <id>, --route-status: the route of REQ-594 step 6 part 5, run by deploy/aws/edge_commands.py.
# The origin secret never appears on a command line: it goes through files only.
# The /_wake* route (REQ-594 step 3, the wake plan section 4) follows what each build
# finds: the wake function's URL found, with AuthType AWS_IAM, the route is in; "not found", it is out, its origin access
# control goes, and the run says so; any other answer, or another AuthType, stops the run before it changes anything.
# The script manages the distribution's whole configuration from its template. Before any change, a build stops unless
# the listing and the configuration read cleanly and the configuration is exactly what the template builds for its own
# values, but for order and AWS's own additions with their defaults (setup-edge.py's AWS_ADDS); the update carries the
# ETag of the configuration checked. So a configuration made elsewhere, also one made between the check and the update,
# is never overwritten. After every deployment the configuration is read back and must hold everything the template
# asked for.
set -euo pipefail
REGION=us-east-2
EDGE_REGION=us-east-1   # CloudFront's certificate, its web ACL and their logs live here
PROJECT=testrobin
ZONE_NAME=testrobin.ai
DOMAIN=app.testrobin.ai
NAME=testrobin-app-edge
SECRET_PARAM=/testrobin/EDGE_ORIGIN_SECRET
CF_ZONE=Z2FDTNDATAQYW2  # the hosted zone of every CloudFront distribution
PREFIX_LIST=com.amazonaws.global.cloudfront.origin-facing
RETENTION=30            # days, for both logs (clause 4)
OLD_TTL=60              # what resolvers may still cache of the old address after the DNS move
WAKE_FUNCTION=testrobin-wake  # the wake function (make setup-wake) and its origin access control's name
TRIES="${EDGE_TRIES:-80}"   # polls
PAUSE="${EDGE_PAUSE:-15}"   # seconds between polls
PY=(python3 -I "$(cd "$(dirname "$0")" && pwd)/setup-edge.py")

die() { echo "FATAL: $*" >&2; exit 1; }
# The service's own code for a failed call, read from the start of the first line with text and for the operation
# that was asked, never looked for anywhere else in a message: a denial can name a caller, or quote an error, that
# holds the word for "not found".
error_code_is() {  # $1 the file with the CLI's stderr, $2 the code (a regular expression), $3 the operation
  local first
  first=$(grep -m 1 '[^[:space:]]' "$1") || return 1
  [[ "$first" =~ ^(aws:\ \[ERROR\]:\ )?An\ error\ occurred\ \(($2)\)\ when\ calling\ the\ $3\ operation ]]
}
need() { [ -n "${1:-}" ] && [ "$1" != "None" ] || die "${2:-empty value}"; }
code() { curl -s -o /dev/null -m 10 -w '%{http_code}' "$@" 2>/dev/null || true; }

# REQ-594 step 6 part 5: the route between the load balancer and the origin name is the edge tool's own executor, with
# its lock, its record and its coordinator (deploy/aws/edge_commands.py; its contract
# the step 6 edge route design): --to-origin, --to-alb [--retry], --to-alb --without-owner,
# --cancel and --route-status go there whole, before anything here reads or builds.
case "${1:-}" in
  --to-origin|--to-alb|--cancel|--route-status|--release) exec python3 -I "$(cd "$(dirname "$0")" && pwd)/edge_commands.py" "$@" ;;
esac
# Every other path here that changes the edge (the build, --switch, --without-wake, --block) or moves the name back
# (--back) runs as an executor too: this machine's one edge lock, kept on fd 9 to this shell's end, then the path's held
# record (a hold of the coordinator) before anything is read; the update of the distribution is an attempt of that
# record. The hold is released at the END of the path's whole run, after its last change and check (the distribution,
# the web ACL, DNS, the load balancer, the plan, the logs), never earlier (the edge contract v .5, section 2); a run that
# stops keeps its hold (and its lock to its end), and nothing releases it from an exit trap.
EDGE=(python3 -I "$(cd "$(dirname "$0")" && pwd)/edge_commands.py")
[ -z "${EDGE_COMMANDS:-}" ] || read -r -a EDGE <<< "$EDGE_COMMANDS"     # the tests' stand-in for the edge tool
EDGE_STATE="${HOME:?}/.testrobin/edge_routes"
pending() { echo "PENDING: $*" >&2; exit 2; }
edge_lock() {
  mkdir -p "$EDGE_STATE" && chmod 700 "$EDGE_STATE" && (umask 077; : >> "$EDGE_STATE/.executor.lock") \
    || die "the edge lock's folder could not be made; nothing was changed"
  exec 9>>"$EDGE_STATE/.executor.lock"
  python3 -I -c 'import fcntl; fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)' 2>/dev/null \
    || die "another edge operation runs on this machine (its lock is held); nothing was changed"
}
held_path() {  # $1 the path: the lock, then its held record (HOLD), before anything is read
  edge_lock
  HOLD=$("${EDGE[@]}" --hold "$1") || die "edge#route could not be held for $1 (see above); nothing was changed"
  echo "edge#route held for $1: operation ${HOLD}"
}
release_hold() {
  "${EDGE[@]}" --release "$HOLD" || die "operation ${HOLD} stays held (see above): make setup-edge ARGS=--route-status"
  echo "edge#route released (operation ${HOLD})"
}

MODE=build
WAKE=follow
[ $# -le 1 ] || die "too many arguments (usage: setup-edge.sh [--switch|--block|--back|--without-wake|--status])"
case "${1:-}" in
  "") ;;
  --without-wake) WAKE=off ;;
  --switch) MODE=switch ;;
  --block) MODE=block ;;
  --back) MODE=back ;;
  --status) MODE=status ;;
  *) die "unknown argument: $1 (usage: setup-edge.sh [--switch|--block|--back|--without-wake|--status])" ;;
esac
for t in aws curl dig openssl python3; do command -v "$t" >/dev/null || die "$t is needed"; done

WORK=$(mktemp -d) || die "mktemp"
chmod 700 "$WORK"
trap 'rm -rf "$WORK"' EXIT

ZONE_ID=$(aws route53 list-hosted-zones-by-name --dns-name "$ZONE_NAME" \
  --query "HostedZones[?Name=='${ZONE_NAME}.'].Id | [0]" --output text)
need "$ZONE_ID" "Route 53 zone ${ZONE_NAME}"
ZONE_ID=${ZONE_ID#/hostedzone/}
read -r ALB_ARN ALB_DNS ALB_ZONE SG < <(aws elbv2 describe-load-balancers --names "${PROJECT}-alb" --region "$REGION" \
  --query 'LoadBalancers[0].[LoadBalancerArn,DNSName,CanonicalHostedZoneId,SecurityGroups[0]]' --output text) || true
need "${ALB_ARN:-}" "load balancer ${PROJECT}-alb"; need "${SG:-}" "the load balancer's security group"
# shellcheck disable=SC2016  # the backticks are JMESPath literals
HTTPS=$(aws elbv2 describe-listeners --load-balancer-arn "$ALB_ARN" --region "$REGION" \
  --query 'Listeners[?Port==`443`].ListenerArn | [0]' --output text)
need "$HTTPS" "HTTPS:443 listener"
# shellcheck disable=SC2016  # the backticks are JMESPath literals
TG=$(aws elbv2 describe-target-groups --load-balancer-arn "$ALB_ARN" --region "$REGION" \
  --query 'length(TargetGroups) == `1` && TargetGroups[0].TargetGroupArn || `none`' --output text)
[ "$TG" != none ] || die "expected exactly one target group behind ${PROJECT}-alb"
PL=$(aws ec2 describe-managed-prefix-lists --region "$REGION" --filters "Name=prefix-list-name,Values=$PREFIX_LIST" \
  --query 'PrefixLists[0].PrefixListId' --output text)
need "$PL" "CloudFront's origin-facing address list"

# --- reads -----------------------------------------------------------------------------------------
cert_arn() {  # the newest ISSUED (or, with "any", PENDING_VALIDATION) certificate for DOMAIN in EDGE_REGION
  aws acm list-certificates --region "$EDGE_REGION" --certificate-statuses ISSUED ${1:+PENDING_VALIDATION} \
    --query "CertificateSummaryList[?DomainName=='${DOMAIN}'].CertificateArn | [0]" --output text
}
acl() {  # "<id> <arn> <lock token>" of the web ACL, or "None"
  aws wafv2 list-web-acls --scope CLOUDFRONT --region "$EDGE_REGION" \
    --query "WebACLs[?Name=='${NAME}'] | [0].[Id,ARN,LockToken]" --output text
}
acl_tag() {  # $1 = arn, $2 = key
  aws wafv2 list-tags-for-resource --resource-arn "$1" --region "$EDGE_REGION" \
    --query "TagInfoForResource.TagList[?Key=='$2'].Value | [0]" --output text
}
acl_rules_mode() {  # $1 = the web ACL's id: count or block, read from its rules as AWS has them now; fails when
  # the read fails or the rules neither all count nor all block. The rules, not a tag, are the truth: a tag
  # write can fail after the change it describes.
  aws wafv2 get-web-acl --name "$NAME" --scope CLOUDFRONT --id "$1" --region "$EDGE_REGION" --output json \
    > "$WORK/acl-now.json" || return 1
  "${PY[@]}" mode "$WORK/acl-now.json"
}
dist() {  # "<id> <arn> <domain> <status>" of the distribution that carries DOMAIN, or "None"
  aws cloudfront list-distributions --query \
    "DistributionList.Items[?Aliases.Items && contains(Aliases.Items, '${DOMAIN}')] | [0].[Id,ARN,DomainName,Status]" \
    --output text
}
dist_tag() {  # $1 = arn, $2 = key
  aws cloudfront list-tags-for-resource --resource "$1" --query "Tags.Items[?Key=='$2'].Value | [0]" --output text
}
dns_target() {  # where DOMAIN's A record points: the alias target, without the final dot
  aws route53 list-resource-record-sets --hosted-zone-id "$ZONE_ID" --start-record-name "$DOMAIN" \
    --start-record-type A --max-items 1 \
    --query "ResourceRecordSets[?Name=='${DOMAIN}.' && Type=='A'] | [0].AliasTarget.DNSName" --output text \
    | sed -e 's/\.$//' -e 's/^dualstack\.//'
}
lock_state() {
  aws elbv2 describe-rules --listener-arn "$HTTPS" --region "$REGION" --output json > "$WORK/rules.json"
  aws elbv2 describe-listeners --listener-arns "$HTTPS" --region "$REGION" \
    --query 'Listeners[0].DefaultActions' --output json > "$WORK/default.json"
  aws ec2 describe-security-groups --group-ids "$SG" --region "$REGION" --output json > "$WORK/sg.json"
  "${PY[@]}" lock "$WORK/rules.json" "$WORK/default.json" "$WORK/sg.json" "$PL"
}
plan() {  # "<arn> <status> <etag> <tier> <both|partial>" of the subscription that holds the distribution $1
  # (both: it also holds the web ACL $2), or "None"
  aws pricing-plan-manager list-subscriptions --region "$EDGE_REGION" --output json > "$WORK/plans.json"
  python3 -I -c '
import json, sys
data = json.load(open(sys.argv[1]))
for s in data.get("subscriptionSummaries") or []:
    arns = s.get("resourceArns") or []
    if sys.argv[2] in arns:
        print(s.get("arn"), s.get("status"), s.get("eTag") or "-", s.get("planTier") or "-",
              "both" if sys.argv[3] in arns else "partial")
        break
else:
    print("None")' "$WORK/plans.json" "$1" "${2:-}"
}

if [ "$MODE" = status ]; then
  echo "certificate (${EDGE_REGION}): $(cert_arn any)"
  # A read that fails is unreadable, never "none".
  if SEEN=$(aws ssm get-parameter --name "$SECRET_PARAM" --region "$REGION" --query Parameter.Name --output text 2>"$WORK/status.err"); then
    echo "origin secret: in SSM"
  elif error_code_is "$WORK/status.err" ParameterNotFound GetParameter; then echo "origin secret: none"
  else echo "origin secret: unreadable ($(grep -m 1 '[^[:space:]]' "$WORK/status.err"))"; fi
  if SEEN=$(acl 2>"$WORK/status.err") && [ -n "$SEEN" ]; then
    read -r A_ID A_ARN _ <<< "$SEEN"
    [ "${A_ID:-None}" = None ] && echo "web ACL: none" \
      || echo "web ACL: ${NAME}, rules $(acl_rules_mode "$A_ID" 2>/dev/null || echo 'unclear (read failed or mixed)')"
  else echo "web ACL: unreadable ($(grep -m 1 '[^[:space:]]' "$WORK/status.err"))"; fi
  # A listing that fails is unreadable, never "none".
  if FOUND=$(dist) && [ -n "$FOUND" ]; then read -r D_ID D_ARN D_DOMAIN D_STATUS <<< "$FOUND"; else D_ID=unreadable; fi
  if [ "$D_ID" = unreadable ]; then echo "distribution: unreadable"
  elif [ "${D_ID:-None}" = None ]; then echo "distribution: none"
  else echo "distribution: ${D_ID} ${D_DOMAIN} ${D_STATUS}; plan: $(plan "$D_ARN" "${A_ARN:-}")"; fi
  echo "${DOMAIN} points at: $(dns_target)"
  echo "load balancer: $(lock_state)"
  if [ "${D_ID:-None}" != None ] && [ "$D_ID" != unreadable ]; then
    echo "wake route: $(aws cloudfront get-distribution-config --id "$D_ID" --query "DistributionConfig.CacheBehaviors.Items[?PathPattern=='/_wake*'].TargetOriginId | [0]" --output text)"
  fi
  exit 0
fi

# --- the edge (built in every mode but --back) ------------------------------------------------------
certificate() {
  local arn rec
  arn=$(cert_arn any)
  if [ "$arn" = None ]; then
    arn=$(aws acm request-certificate --region "$EDGE_REGION" --domain-name "$DOMAIN" \
      --validation-method DNS --idempotency-token testrobinedge --query CertificateArn --output text)
  fi
  for _ in $(seq 1 "$TRIES"); do
    rec=$(aws acm describe-certificate --certificate-arn "$arn" --region "$EDGE_REGION" --query \
      'Certificate.DomainValidationOptions[0].ResourceRecord.[Name,Value]' --output text)
    read -r RN RV <<< "$rec"
    # Until ACM has made the record, the query prints a single None (the record is missing), not two values.
    [ "${RN:-None}" != None ] && [ "${RV:-None}" != None ] && break
    sleep "$PAUSE"
  done
  need "${RN:-}" "the certificate's validation record"; need "${RV:-}" "the certificate's validation record"
  printf '{"Changes":[{"Action":"UPSERT","ResourceRecordSet":{"Name":"%s","Type":"CNAME","TTL":300,"ResourceRecords":[{"Value":"%s"}]}}]}' \
    "$RN" "$RV" > "$WORK/validation.json"
  aws route53 change-resource-record-sets --hosted-zone-id "$ZONE_ID" --change-batch "file://$WORK/validation.json" >/dev/null
  for _ in $(seq 1 "$TRIES"); do
    [ "$(aws acm describe-certificate --certificate-arn "$arn" --region "$EDGE_REGION" \
      --query Certificate.Status --output text)" = ISSUED ] && { CERT=$arn; return; }
    sleep "$PAUSE"
  done
  die "the certificate for ${DOMAIN} in ${EDGE_REGION} was not issued in time"
}

origin_secret() {  # leaves the stored secret in $WORK/secret (mode 600), creating it in SSM the first time
  # Only "there is no such parameter", read from the error's code at its place, is a reason to create one: a refusal,
  # throttling or a failed decryption is a read that failed, and the script stops with the origin value, the firewall
  # and the distribution unchanged (the certificate's request comes before this and may have been made). A created
  # value is never taken from the local file: the parameter is created without overwriting and then read back, so
  # when another creator was first, theirs is the one used.
  (umask 077
   read_secret() {
     aws ssm get-parameter --name "$SECRET_PARAM" --region "$REGION" --with-decryption \
       --query Parameter.Value --output text > "$WORK/secret" 2> "$WORK/secret.err"
   }
   if ! read_secret; then
     error_code_is "$WORK/secret.err" ParameterNotFound GetParameter \
       || die "the origin secret could not be read ($(grep -m 1 '[^[:space:]]' "$WORK/secret.err" || echo 'no error text')); the origin value, the firewall and the distribution were not changed"
     openssl rand -hex 32 > "$WORK/secret.new"
     aws ssm put-parameter --name "$SECRET_PARAM" --region "$REGION" --type SecureString --no-overwrite \
       --value "file://$WORK/secret.new" >/dev/null 2> "$WORK/secret.err" \
       || error_code_is "$WORK/secret.err" ParameterAlreadyExists PutParameter \
       || die "the origin secret could not be created ($(grep -m 1 '[^[:space:]]' "$WORK/secret.err" || echo 'no error text'))"
     rm -f "$WORK/secret.new"
     read_secret || die "the stored origin value could not be read back after its create ($(grep -m 1 '[^[:space:]]' "$WORK/secret.err" || echo 'no error text')); the firewall and the distribution were not changed. Run this again"
   fi
   # a read that answers nothing, or the CLI's word for no value, is not a value
   { grep -q '[^[:space:]]' "$WORK/secret" && ! grep -qx None "$WORK/secret"; } || die "the origin value read from SSM is empty; the firewall and the distribution were not changed")
}

web_acl() {  # $1 = count or block; leaves ACL_ARN
  local id arn token want
  "${PY[@]}" rules "$1" > "$WORK/acl-rules.json"
  "${PY[@]}" bodies > "$WORK/acl-bodies.json"
  "${PY[@]}" protection > "$WORK/acl-protection.json"
  python3 -I -c 'import json,sys; print(json.dumps([json.load(open(f)) for f in sys.argv[1:]]))' \
    "$WORK/acl-rules.json" "$WORK/acl-bodies.json" "$WORK/acl-protection.json" > "$WORK/acl-all.json"
  want=$(shasum -a 256 "$WORK/acl-all.json" | cut -c1-16)
  read -r id arn token <<< "$(acl)"
  if [ "${id:-None}" = None ]; then
    arn=$(aws wafv2 create-web-acl --name "$NAME" --scope CLOUDFRONT --region "$EDGE_REGION" \
      --cli-binary-format raw-in-base64-out --default-action Allow={} \
      --visibility-config "SampledRequestsEnabled=false,CloudWatchMetricsEnabled=true,MetricName=${NAME}" \
      --rules "file://$WORK/acl-rules.json" --custom-response-bodies "file://$WORK/acl-bodies.json" \
      --data-protection-config "file://$WORK/acl-protection.json" \
      --query Summary.ARN --output text)
  elif [ "$(acl_tag "$arn" testrobin:rules)" != "$want" ]; then
    aws wafv2 update-web-acl --name "$NAME" --scope CLOUDFRONT --region "$EDGE_REGION" --id "$id" --lock-token "$token" \
      --cli-binary-format raw-in-base64-out --default-action Allow={} \
      --visibility-config "SampledRequestsEnabled=false,CloudWatchMetricsEnabled=true,MetricName=${NAME}" \
      --rules "file://$WORK/acl-rules.json" --custom-response-bodies "file://$WORK/acl-bodies.json" \
      --data-protection-config "file://$WORK/acl-protection.json" >/dev/null
  fi
  aws wafv2 tag-resource --resource-arn "$arn" --region "$EDGE_REGION" \
    --tags "Key=testrobin:rules,Value=$want" "Key=testrobin:mode,Value=$1" >/dev/null
  ACL_ARN=$arn
}

log_group() {  # $1 = name; created with RETENTION days, its ARN (without :*) echoed
  aws logs create-log-group --log-group-name "$1" --region "$EDGE_REGION" 2>/dev/null || true
  aws logs put-retention-policy --log-group-name "$1" --retention-in-days "$RETENTION" --region "$EDGE_REGION"
  aws logs describe-log-groups --log-group-name-prefix "$1" --region "$EDGE_REGION" \
    --query "logGroups[?logGroupName=='$1'] | [0].arn" --output text | sed 's/:\*$//'
}

wake_lookup() {  # sets WAKE_HOST: the wake function's URL host, or empty when the route is out (A2's three cases)
  local found url auth
  WAKE_HOST=""
  if [ "$WAKE" = off ]; then echo "the /_wake* route is left out (--without-wake)"; return 0; fi
  if found=$(aws lambda get-function-url-config --function-name "$WAKE_FUNCTION" --region "$REGION" \
      --query '[FunctionUrl,AuthType]' --output text 2>"$WORK/wake.err"); then
    read -r url auth <<< "$found"
    # A URL that Lambda would serve without a signature is never routed.
    [ "${auth:-}" = AWS_IAM ] \
      || die "the wake function's URL is AuthType ${auth:-unknown}, not AWS_IAM: make setup-wake corrects it; nothing was changed"
    WAKE_HOST=${url#https://}; WAKE_HOST=${WAKE_HOST%/}
    need "$WAKE_HOST" "the wake function's URL"
    echo "the wake function's URL found: the /_wake* route is in"
  elif error_code_is "$WORK/wake.err" ResourceNotFoundException GetFunctionUrlConfig; then
    echo "no wake function: the /_wake* route is out"
  else
    cat "$WORK/wake.err" >&2
    die "could not tell whether the wake function's URL exists; nothing was changed"
  fi
}

drift_check() {  # before any change: an existing distribution holds only what this script manages.
  # Sets CHECKED (the distribution's line, or None) and CHECKED_ETAG; the update binds to both:
  # a failed or empty listing is never taken for "no distribution", and the configuration checked is
  # the one the update replaces, by its ETag.
  local id
  CHECKED=$(dist) || die "could not read the CloudFront distributions; nothing was changed"
  read -r id _ <<< "$CHECKED"
  [ -n "${id:-}" ] || die "the CloudFront distributions' answer was empty; nothing was changed"
  CHECKED_ETAG=""
  [ "$id" != None ] || return 0   # AWS's explicit answer: no distribution carries the domain yet
  aws cloudfront get-distribution-config --id "$id" --output json > "$WORK/checked.json" \
    || die "could not read the distribution's configuration; nothing was changed"
  CHECKED_ETAG=$(python3 -I -c 'import json, sys
answer = json.load(open(sys.argv[1]))
json.dump(answer["DistributionConfig"], open(sys.argv[2], "w"))
print(answer["ETag"])' "$WORK/checked.json" "$WORK/before.json") || die "the distribution's configuration is unreadable; nothing was changed"
  need "$CHECKED_ETAG" "the distribution's ETag"
  if ! "${PY[@]}" managed "$WORK/before.json"; then
    [ "$("${EDGE[@]}" --shape-of "$WORK/before.json")" != origin ] \
      || die "the edge is at the origin (route direct): make setup-edge ARGS=--to-alb first; nothing was changed"
    die "nothing was changed: bring the distribution back to what make setup-edge builds, or change the template first"
  fi
}

wake_access() {  # sets OAC_ID: the origin access control that signs every request to the wake function, made once
  OAC_ID=$(aws cloudfront list-origin-access-controls \
    --query "OriginAccessControlList.Items[?Name=='${WAKE_FUNCTION}'].Id | [0]" --output text)
  if [ "${OAC_ID:-None}" = None ]; then
    OAC_ID=$(aws cloudfront create-origin-access-control --origin-access-control-config \
      "Name=${WAKE_FUNCTION},Description=TestRobin wake function (REQ-594),SigningProtocol=sigv4,SigningBehavior=always,OriginAccessControlOriginType=lambda" \
      --query OriginAccessControl.Id --output text)
  fi
  need "$OAC_ID" "the wake function's origin access control"
}

wake_access_gone() {  # after the distribution is deployed without the route, its origin access control goes
  local id etag
  id=$(aws cloudfront list-origin-access-controls \
    --query "OriginAccessControlList.Items[?Name=='${WAKE_FUNCTION}'].Id | [0]" --output text)
  [ "${id:-None}" != None ] || return 0
  etag=$(aws cloudfront get-origin-access-control --id "$id" --query ETag --output text)
  aws cloudfront delete-origin-access-control --id "$id" --if-match "$etag"
  echo "the wake function's origin access control deleted"
}

distribution() {  # leaves D_ID D_ARN D_DOMAIN; works on the distribution drift_check read, by its ETag
  local ref want outcome
  read -r D_ID D_ARN D_DOMAIN _ <<< "$CHECKED"
  ref="${NAME}-$(date -u +%Y%m%dT%H%M%S)"  # a new distribution's reference must be new
  if [ "${D_ID:-None}" != None ]; then
    ref=$(python3 -I -c 'import json, sys; print(json.load(open(sys.argv[1]))["CallerReference"])' "$WORK/before.json")
  fi
  OAC_ID=""
  [ -z "${WAKE_HOST:-}" ] || wake_access
  "${PY[@]}" distribution "$ref" "$ALB_DNS" "$CERT" "$ACL_ARN" "$WORK/secret" "${WAKE_HOST:-}" "$OAC_ID" > "$WORK/dist.json"
  want=$("${PY[@]}" digest "$WORK/dist.json")
  if [ "${D_ID:-None}" = None ]; then
    read -r D_ID D_ARN D_DOMAIN <<< "$(aws cloudfront create-distribution --distribution-config "file://$WORK/dist.json" \
      --query 'Distribution.[Id,ARN,DomainName]' --output text)"
  elif [ "$(dist_tag "$D_ARN" testrobin:config)" != "$want" ]; then
    # The ETag of the configuration drift_check read: a change made since then makes CloudFront refuse the update,
    # and it is never overwritten. The update is an attempt of the held record: stored,
    # authorized, one request; a rerun first settles what an earlier run left open (the edge tool's design).
    outcome=$("${EDGE[@]}" --held-update "$HOLD" "$D_ID" "$CHECKED_ETAG" "$WORK/dist.json" | head -n 1) || true
    case "$outcome" in
      accepted) ;;
      replayed) pending "an earlier run's stored update was sent again and accepted; run make setup-edge again for this checkout (operation ${HOLD} stays held)" ;;
      *) pending "the distribution's update was ${outcome:-not settled}: it changed after it was checked, or the update failed; nothing of it was overwritten. Operation ${HOLD} stays held: run make setup-edge again" ;;
    esac
  fi
  aws cloudfront tag-resource --resource "$D_ARN" --tags "Items=[{Key=testrobin:config,Value=$want}]"
  echo "waiting for CloudFront to deploy ${D_ID} (several minutes)"
  aws cloudfront wait distribution-deployed --id "$D_ID"
  aws cloudfront get-distribution-config --id "$D_ID" --query DistributionConfig --output json > "$WORK/live.json" \
    || die "could not read the distribution's configuration back"
  "${PY[@]}" holds "$WORK/dist.json" "$WORK/live.json" || die "check the distribution ${D_ID}"
}

edge_logs() {  # WAF log and CloudFront access log, both kept RETENTION days (clause 4); neither may hold a
  # credential (REQ-063/064): the WAF log redacts the URI path, query and credential headers and keeps only
  # requests a rule matched; CloudFront's log has no URI, query, cookie or referer field
  local waf cf dest id fields=()
  waf=$(log_group "aws-waf-logs-${NAME}")
  "${PY[@]}" logging "$waf" "$ACL_ARN" > "$WORK/waf-logging.json"
  aws wafv2 put-logging-configuration --region "$EDGE_REGION" \
    --logging-configuration "file://$WORK/waf-logging.json" >/dev/null
  cf=$(log_group "/aws/cloudfront/${NAME}")
  aws logs put-delivery-source --name "$NAME" --resource-arn "$D_ARN" --log-type ACCESS_LOGS \
    --region "$EDGE_REGION" >/dev/null
  dest=$(aws logs put-delivery-destination --name "${NAME}-logs" --region "$EDGE_REGION" \
    --delivery-destination-configuration "destinationResourceArn=${cf}" --output-format json \
    --query deliveryDestination.arn --output text)
  IFS=, read -r -a fields <<< "$("${PY[@]}" cf-fields)"
  id=$(aws logs describe-deliveries --region "$EDGE_REGION" \
    --query "deliveries[?deliverySourceName=='${NAME}'].id | [0]" --output text)
  if [ "${id:-None}" = None ]; then
    aws logs create-delivery --delivery-source-name "$NAME" --delivery-destination-arn "$dest" \
      --record-fields "${fields[@]}" --region "$EDGE_REGION" >/dev/null
  else
    aws logs update-delivery-configuration --id "$id" --record-fields "${fields[@]}" --region "$EDGE_REGION" >/dev/null
  fi
}

via_edge() {  # $1 = path, rest = curl options; through the distribution's own address, as DOMAIN
  local ip path=$1; shift
  ip=$(dig +short A "$D_DOMAIN" | grep -E '^[0-9.]+$' | head -1)
  need "$ip" "an address for ${D_DOMAIN}"
  curl -s -m 15 --resolve "${DOMAIN}:443:${ip}" "$@" "https://${DOMAIN}${path}" 2>/dev/null || true
}

check_edge() {  # REQ-574 phase A clause 6: the app answers through the distribution before DNS moves
  local ok=no
  for _ in $(seq 1 "$TRIES"); do
    if via_edge /health -D "$WORK/h.txt" | grep -q '"status": *"ok"' && grep -qi '^via:.*cloudfront' "$WORK/h.txt"; then
      ok=yes; break
    fi
    sleep "$PAUSE"
  done
  [ "$ok" = yes ] || die "the app does not answer through ${D_DOMAIN}; nothing users reach was changed"
  [ "$(via_edge /.well-known/agent-card.json -o /dev/null -w '%{http_code}')" = 200 ] || die "agent card through the edge"
  [ "$(via_edge /a2a -o /dev/null -w '%{http_code}' -X POST -H 'Content-Type: application/json' -d '{}')" = 401 ] \
    || die "A2A without a key must get 401 through the edge"
  [ "$(via_edge /traces -o /dev/null -w '%{http_code}')" = 401 ] || die "/traces without a login must get 401 through the edge"
  [ "$(via_edge /ws -o /dev/null -w '%{http_code}' --http1.1 -H 'Connection: Upgrade' -H 'Upgrade: websocket' \
      -H 'Sec-WebSocket-Version: 13' -H 'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==' -m 5)" = 101 ] \
    || die "a WebSocket upgrade must pass through the edge"
  if [ -n "${WAKE_HOST:-}" ]; then
    via_edge /_wake/status | python3 -I -c 'import json, sys; sys.exit(0 if isinstance(json.load(sys.stdin).get("state"), str) else 1)' \
      2>/dev/null || die "GET /_wake/status does not answer through ${D_DOMAIN}; make setup-edge ARGS=--without-wake takes the route out"
    echo "the wake route answers through ${D_DOMAIN}: GET /_wake/status"
  fi
  echo "edge checked through ${D_DOMAIN}: health, agent card, A2A 401, /traces 401, WebSocket 101"
}

current_mode() {  # the mode to build with: count for a new web ACL, else the mode its rules have now. Only --block
  # changes it. A read that fails or is unclear stops the run before anything changes, so a rebuild never turns
  # blocking rules into counting ones (REQ-574 phase A clause 3). It runs inside $(...), where bash 3.2
  # does not apply set -e, so every failure is checked here, and the caller checks the status.
  local out id
  out=$(acl) || die "could not read the web ACLs; nothing was changed"
  if [ "$out" = None ]; then echo count; return 0; fi
  read -r id _ <<< "$out"
  [ -n "${id:-}" ] && [ "$id" != None ] || die "could not read the web ACL ${NAME}; nothing was changed"
  acl_rules_mode "$id" || die "could not tell whether the web ACL ${NAME} counts or blocks; nothing was changed"
}

build() {  # $1 = the rules' mode: count, or the existing web ACL's (current_mode)
  certificate
  origin_secret
  web_acl "$1"
  distribution
  edge_logs
  check_edge
  # The route is out (--without-wake, or no wake function): once the distribution is deployed without it, its
  # origin access control goes too, also when a build takes out a route that was in.
  [ -n "${WAKE_HOST:-}" ] || wake_access_gone
}

# --- the load balancer -----------------------------------------------------------------------------
sg_has() {  # $1 = world443, world80 or pl443: "yes" when the security group allows it now
  aws ec2 describe-security-groups --group-ids "$SG" --region "$REGION" --output json > "$WORK/sg-now.json"
  python3 -I -c '
import json, sys
perms = (json.load(open(sys.argv[1])).get("SecurityGroups") or [{}])[0].get("IpPermissions") or []
what, pl = sys.argv[2], sys.argv[3]
port = 80 if what == "world80" else 443
def match(p):
    if p.get("FromPort") != port:
        return False
    if what == "pl443":
        return any(x.get("PrefixListId") == pl for x in p.get("PrefixListIds") or [])
    return any(r.get("CidrIp") == "0.0.0.0/0" for r in p.get("IpRanges") or [])
print("yes" if any(match(p) for p in perms) else "no")' "$WORK/sg-now.json" "$1" "$PL"
}
sg_rule() {  # $1 = authorize or revoke, $2 = world443, world80 or pl443
  if [ "$2" = pl443 ]; then
    printf '[{"IpProtocol":"tcp","FromPort":443,"ToPort":443,"PrefixListIds":[{"PrefixListId":"%s"%s}]}]' "$PL" \
      "$([ "$1" = authorize ] && echo ',"Description":"CloudFront only (REQ-574)"')" > "$WORK/sg-rule.json"
    aws ec2 "$1-security-group-ingress" --group-id "$SG" --region "$REGION" --ip-permissions "file://$WORK/sg-rule.json"
  else
    aws ec2 "$1-security-group-ingress" --group-id "$SG" --region "$REGION" --protocol tcp --port "${2#world}" \
      --cidr 0.0.0.0/0
  fi
}
allow() {  # $1 = world443, world80 or pl443: authorized and checked; only "already there" may fail
  local err
  if ! err=$(sg_rule authorize "$1" 2>&1 >/dev/null); then
    grep -q 'InvalidPermission.Duplicate' <<< "$err" || die "could not allow ${1} (${err}); nothing was removed"
  fi
  [ "$(sg_has "$1")" = yes ] || die "${1} is not allowed after authorizing it; nothing was removed"
}
disallow() {  # $1 = world443, world80 or pl443: revoked; only "not there" may fail
  if ! sg_rule revoke "$1" >/dev/null 2>"$WORK/revoke.err"; then
    error_code_is "$WORK/revoke.err" 'InvalidPermission\.NotFound' RevokeSecurityGroupIngress \
      || die "could not remove ${1} ($(grep -m 1 '[^[:space:]]' "$WORK/revoke.err" | head -c 300)); check the security group"
  fi
}

direct_all() {  # $1 = the status every node of the load balancer must give a direct request without the header.
  # A listener change takes some seconds to reach every node (live 2026-11-06: the first switch checked at once,
  # got the old answer and stopped), so this polls until all of them answer so; it fails after TRIES polls.
  local ips ip all
  for _ in $(seq 1 "$TRIES"); do
    ips=$(dig +short A "$ALB_DNS" | grep -E '^[0-9.]+$' || true)
    all=no; [ -z "$ips" ] || all=yes  # no address at all is no answer, never a pass
    for ip in $ips; do
      [ "$(code --resolve "${DOMAIN}:443:${ip}" "https://${DOMAIN}/health")" = "$1" ] || { all=no; break; }
    done
    [ "$all" = yes ] && return 0
    sleep "$PAUSE"
  done
  return 1
}

lock() {
  "${PY[@]}" conditions "$WORK/secret" > "$WORK/conditions.json"
  "${PY[@]}" forward "$TG" > "$WORK/forward.json"
  "${PY[@]}" deny > "$WORK/deny.json"
  aws elbv2 describe-rules --listener-arn "$HTTPS" --region "$REGION" --output json > "$WORK/rules.json"
  if ! grep -q '"HttpHeaderName": "X-TestRobin-Origin"' "$WORK/rules.json"; then
    aws elbv2 create-rule --listener-arn "$HTTPS" --region "$REGION" --priority 1 \
      --conditions "file://$WORK/conditions.json" --actions "file://$WORK/forward.json" >/dev/null
  fi
  aws elbv2 modify-listener --listener-arn "$HTTPS" --region "$REGION" --default-actions "file://$WORK/deny.json" >/dev/null
  direct_all 403 || die "a direct request without the header must get 403; run --back"
  allow pl443  # CloudFront's way in exists before the open one goes
  disallow world443
  disallow world80
  [ "$(lock_state)" = locked ] || die "the load balancer is not locked as expected: $(lock_state); run --back"
}

unlock() {
  local rule
  allow world443  # the open way in exists before CloudFront's goes
  allow world80
  disallow pl443
  "${PY[@]}" forward "$TG" > "$WORK/forward.json"
  aws elbv2 modify-listener --listener-arn "$HTTPS" --region "$REGION" --default-actions "file://$WORK/forward.json" >/dev/null
  for rule in $(aws elbv2 describe-rules --listener-arn "$HTTPS" --region "$REGION" --query \
      "Rules[?Conditions[?Field=='http-header' && HttpHeaderConfig.HttpHeaderName=='X-TestRobin-Origin']].RuleArn" \
      --output text); do
    aws elbv2 delete-rule --rule-arn "$rule" --region "$REGION"
  done
  [ "$(lock_state)" = open ] || die "the load balancer is not open again: $(lock_state)"
}

point() {  # $1 = DNS name, $2 = its hosted zone: DOMAIN's A and AAAA records alias to it
  printf '{"Changes":[%s,%s]}' \
    "$(printf '{"Action":"UPSERT","ResourceRecordSet":{"Name":"%s.","Type":"A","AliasTarget":{"HostedZoneId":"%s","DNSName":"%s.","EvaluateTargetHealth":false}}}' "$DOMAIN" "$2" "$1")" \
    "$(printf '{"Action":"UPSERT","ResourceRecordSet":{"Name":"%s.","Type":"AAAA","AliasTarget":{"HostedZoneId":"%s","DNSName":"%s.","EvaluateTargetHealth":false}}}' "$DOMAIN" "$2" "$1")" \
    > "$WORK/point.json"
  local id
  id=$(aws route53 change-resource-record-sets --hosted-zone-id "$ZONE_ID" --change-batch "file://$WORK/point.json" \
    --query ChangeInfo.Id --output text)
  aws route53 wait resource-record-sets-changed --id "$id"
}

subscribe() {  # the flat-rate Pro plan for the distribution and its web ACL (2026-11-05), ACTIVE
  local arn status etag tier cover payg="the edge itself is switched and works, on pay-as-you-go pricing meanwhile"
  read -r arn status etag tier cover <<< "$(plan "$D_ARN" "$ACL_ARN")"
  if [ "${arn:-None}" != None ] && { [ "$tier" != PRO ] || [ "$cover" != both ]; }; then
    die "the distribution already has a plan subscription (${tier}, ${cover}) that is not the Pro plan for it and its web ACL; ${payg}"
  fi
  if [ "${arn:-None}" = None ]; then
    aws pricing-plan-manager create-subscription --region "$EDGE_REGION" --plan-family CloudFront --plan-tier PRO \
      --resource-arns "$D_ARN" "$ACL_ARN" >/dev/null
  fi
  for _ in $(seq 1 "$TRIES"); do
    read -r arn status etag tier cover <<< "$(plan "$D_ARN" "$ACL_ARN")"
    case "$status" in
      ACTIVE)
        [ "$tier" = PRO ] && [ "$cover" = both ] || die "the active plan is ${tier} (${cover}), not Pro for both; ${payg}"
        echo "plan: Pro, ACTIVE"; return ;;
      PENDING_APPROVAL)
        aws pricing-plan-manager approve-paid-subscription --region "$EDGE_REGION" --arn "$arn" --if-match "$etag" >/dev/null ;;
      FAILED|CANCELLED|CANCELED|None|"")
        die "the Pro plan subscription is ${status:-missing}; ${payg}" ;;
    esac
    sleep "$PAUSE"
  done
  die "the Pro plan subscription is still ${status} after ${TRIES} checks; ${payg}"
}

case "$MODE" in
  build)
    held_path build
    RULES_MODE=$(current_mode) || exit 1
    wake_lookup
    drift_check
    build "$RULES_MODE"
    TARGET=$(dns_target) || TARGET="(not read)"        # read before the release: the release is the run's last call
    release_hold                                       # after the build's last change and check (v .5)
    echo "built; ${DOMAIN} still points at ${TARGET}. Next, when approved: make setup-edge ARGS=--switch"
    ;;
  block)
    held_path block
    read -r _ A_ARN _ <<< "$(acl)"
    [ "${A_ARN:-None}" != None ] || die "no web ACL yet; build the edge first"
    web_acl block
    release_hold
    echo "the web ACL's rules now block (REQ-574 phase A, clause 3)"
    ;;
  switch)
    held_path build
    RULES_MODE=$(current_mode) || exit 1
    wake_lookup
    drift_check
    build "$RULES_MODE"
    point "$D_DOMAIN" "$CF_ZONE"
    echo "${DOMAIN} points at ${D_DOMAIN}; waiting for this machine to reach it through CloudFront"
    for _ in $(seq 1 "$TRIES"); do
      curl -s -m 10 -D "$WORK/h.txt" -o /dev/null "https://${DOMAIN}/health" 2>/dev/null || true
      grep -qi '^via:.*cloudfront' "$WORK/h.txt" 2>/dev/null && break
      sleep "$PAUSE"
    done
    grep -qi '^via:.*cloudfront' "$WORK/h.txt" || die "${DOMAIN} does not answer through CloudFront yet; run --back"
    echo "waiting $((2 * OLD_TTL)) s for resolvers that still cache the load balancer's address"
    sleep $((2 * OLD_TTL))
    lock
    [ "$(code "https://${DOMAIN}/health")" = 200 ] || die "${DOMAIN} does not answer after the lock; run --back"
    subscribe
    release_hold                                       # after the switch's last change and check: DNS, the lock, the plan
    echo "switched: ${DOMAIN} -> CloudFront ${D_ID} with WAF ${NAME}; the load balancer answers only the distribution"
    ;;
  back)
    held_path back
    "${EDGE[@]}" --back-guard || die "the way back by DNS is refused (see above); nothing was changed"
    unlock
    direct_all 200 || die "the load balancer does not answer directly yet; ${DOMAIN} still points at the distribution, which reaches it"
    point "$ALB_DNS" "$ALB_ZONE"
    release_hold
    echo "back: ${DOMAIN} -> the load balancer, which accepts direct requests again; the distribution and its plan stay"
    ;;
esac
