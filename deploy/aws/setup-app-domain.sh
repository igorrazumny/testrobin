#!/usr/bin/env bash
# REQ-592 criterion 4 (phase 1 of REQ-594): serve the app at app.testrobin.ai through the
# existing load balancer, over HTTPS, before the apex moves to the static site.
# The testrobin.ai zone is in Route 53, so this script writes its own DNS records: the ACM
# validation CNAME, and app.testrobin.ai (A + AAAA alias) -> the load balancer.
# app.testrobin.ai is a new public name: run this only with authorization.
# Verified means: /health answers ok, the start page answers 200, a login with a made-up
# email is refused by the database (401; no real credentials are used), and plain HTTP
# redirects to HTTPS. Idempotent: safe to re-run.
# The way back: --remove deletes the app.testrobin.ai records and its HTTP redirect rule.
# A :80 rule that names app.testrobin.ai but is not the script's own redirect stops both
# modes before any change, so a rule shared with another host is never touched.
# The certificate stays on the listener; without the records it has no effect.
set -euo pipefail
REGION=us-east-2
PROJECT=testrobin
ZONE_NAME=testrobin.ai
DOMAIN=app.testrobin.ai
TRIES="${SETUP_TRIES:-60}"   # polls for the certificate and for the verification
PAUSE="${SETUP_PAUSE:-15}"   # seconds between polls (60 x 15 s also outlasts a cached "no such name")

die() { echo "FATAL: $*" >&2; exit 1; }
need() { [ -n "${1:-}" ] && [ "$1" != "None" ] || die "${2:-empty value}"; }

MODE=apply
[ $# -le 1 ] || die "too many arguments (usage: setup-app-domain.sh [--remove])"
case "${1:-}" in
  "") ;;
  --remove) MODE=remove ;;
  *) die "unknown argument: $1 (usage: setup-app-domain.sh [--remove])" ;;
esac

ZONE_ID=$(aws route53 list-hosted-zones-by-name --dns-name "$ZONE_NAME" \
  --query "HostedZones[?Name=='${ZONE_NAME}.'].Id | [0]" --output text)
need "$ZONE_ID" "Route 53 zone ${ZONE_NAME}"
ZONE_ID=${ZONE_ID#/hostedzone/}

read -r ALB_ARN ALB_DNS ALB_ZONE < <(aws elbv2 describe-load-balancers --names "${PROJECT}-alb" \
  --region "$REGION" --query 'LoadBalancers[0].[LoadBalancerArn,DNSName,CanonicalHostedZoneId]' --output text) || true
need "${ALB_ARN:-}" "load balancer ${PROJECT}-alb"
need "${ALB_DNS:-}" "load balancer DNS name"
need "${ALB_ZONE:-}" "load balancer hosted zone id"

listener() {  # $1 = port
  aws elbv2 describe-listeners --load-balancer-arn "$ALB_ARN" --region "$REGION" \
    --query "Listeners[?Port==\`$1\`].ListenerArn | [0]" --output text
}
HTTP_ARN=$(listener 80);   need "$HTTP_ARN" "HTTP:80 listener"
HTTPS_ARN=$(listener 443); need "$HTTPS_ARN" "HTTPS:443 listener (setup-https.sh creates it)"

RECORDS="ResourceRecordSets[?Name=='${DOMAIN}.' && (Type=='A' || Type=='AAAA')]"

WORK=$(mktemp -d) || die "mktemp"
trap 'rm -rf "$WORK"' EXIT

# The :80 rules, read once before anything changes. Only this script's own redirect is ever
# adopted or deleted: one host-header condition naming exactly DOMAIN and one redirect to
# HTTPS:443 with 301 that keeps the host, path and query (AWS's defaults, which this script
# creates). Any other rule that names DOMAIN (a shared host list, extra conditions,
# another action) stops the script here, before any change. Only host-header values are read,
# since other condition types keep theirs elsewhere (HttpHeaderConfig, ...), and absent fields
# count as empty. Prints "<own rule ARN or None> <first free priority from 11>".
CLASSIFY='
import json, os, sys
domain = os.environ["DOMAIN"]
rules = json.load(open(sys.argv[1])).get("Rules") or []
own, other, used = [], [], set()
for r in rules:
    used.add(str(r.get("Priority")))
    conds = r.get("Conditions") or []
    hosts = [v for c in conds if c.get("Field") == "host-header"
             for v in (c.get("Values") or (c.get("HostHeaderConfig") or {}).get("Values") or [])]
    if domain not in hosts:
        continue
    acts = r.get("Actions") or []
    rc = (acts[0].get("RedirectConfig") or {}) if len(acts) == 1 else {}
    if (len(conds) == 1 and hosts == [domain] and acts[0].get("Type") == "redirect"
            and rc.get("Protocol") == "HTTPS" and str(rc.get("Port")) == "443"
            and rc.get("StatusCode") == "HTTP_301"
            and rc.get("Host", "#{host}") == "#{host}" and rc.get("Path", "/#{path}") == "/#{path}"
            and rc.get("Query", "#{query}") == "#{query}"):
        own.append(r["RuleArn"])
    else:
        other.append(r["RuleArn"])
if other or len(own) > 1:
    sys.stderr.write("rules naming %s that are not one dedicated redirect: %s\n" % (domain, " ".join(other + own)))
    sys.exit(3)
p = 11
while str(p) in used:
    p += 1
print(own[0] if own else "None", p)
'
aws elbv2 describe-rules --listener-arn "$HTTP_ARN" --region "$REGION" --output json > "$WORK/rules80.json"
RULEINFO=$(DOMAIN="$DOMAIN" python3 -I -c "$CLASSIFY" "$WORK/rules80.json") \
  || die "a :80 rule names ${DOMAIN} but is not this script's own redirect; nothing was changed. Resolve it by hand."
read -r RULE PRIORITY <<< "$RULEINFO"
[ -n "${RULE:-}" ] || die "the :80 rule lookup returned nothing"
case "${PRIORITY:-}" in ''|*[!0-9]*) die "no free :80 rule priority (got '${PRIORITY:-}')" ;; esac

change() {  # $1 = change-batch file; prints the change id
  aws route53 change-resource-record-sets --hosted-zone-id "$ZONE_ID" \
    --change-batch "file://$1" --query 'ChangeInfo.Id' --output text
}

if [ "$MODE" = remove ]; then
  N=$(aws route53 list-resource-record-sets --hosted-zone-id "$ZONE_ID" \
    --query "length(${RECORDS})" --output text)
  if [ "${N:-0}" != 0 ]; then
    # Delete exactly what is stored, so the batch matches the live records.
    aws route53 list-resource-record-sets --hosted-zone-id "$ZONE_ID" \
      --query "{Changes: ${RECORDS}.{Action: 'DELETE', ResourceRecordSet: @}}" --output json > "$WORK/remove.json"
    change "$WORK/remove.json" >/dev/null
    echo "removed the ${DOMAIN} records ($N)"
  else
    echo "no ${DOMAIN} records to remove"
  fi
  if [ "$RULE" != "None" ]; then
    aws elbv2 delete-rule --rule-arn "$RULE" --region "$REGION" >/dev/null
    echo "removed the :80 redirect for ${DOMAIN}"
  fi
  echo "the certificate stays on the listener; without the records it has no effect"
  exit 0
fi

echo "### certificate for ${DOMAIN} ###"
CERT_ARN=$(aws acm list-certificates --region "$REGION" --certificate-statuses PENDING_VALIDATION ISSUED \
  --query "CertificateSummaryList[?DomainName=='${DOMAIN}'].CertificateArn | [0]" --output text)
if [ -z "$CERT_ARN" ] || [ "$CERT_ARN" = "None" ]; then
  CERT_ARN=$(aws acm request-certificate --domain-name "$DOMAIN" --validation-method DNS \
    --region "$REGION" --tags Key=project,Value="$PROJECT" Key=req,Value=REQ-592 \
    --query CertificateArn --output text)
  echo "requested $CERT_ARN"
fi
need "$CERT_ARN" "certificate for ${DOMAIN}"

# The validation record appears a few seconds after the request.
VNAME=""; VVALUE=""
for _ in $(seq 1 "$TRIES"); do
  read -r VNAME VVALUE < <(aws acm describe-certificate --certificate-arn "$CERT_ARN" --region "$REGION" \
    --query 'Certificate.DomainValidationOptions[0].ResourceRecord.[Name,Value]' --output text) || true
  [ -n "$VNAME" ] && [ "$VNAME" != "None" ] && break
  sleep "$PAUSE"
done
need "$VNAME" "validation record for ${DOMAIN}"
need "$VVALUE" "validation value for ${DOMAIN}"
printf '{"Changes":[{"Action":"UPSERT","ResourceRecordSet":{"Name":"%s","Type":"CNAME","TTL":300,"ResourceRecords":[{"Value":"%s"}]}}]}' \
  "$VNAME" "$VVALUE" > "$WORK/validation.json"
change "$WORK/validation.json" >/dev/null

ST=""
for i in $(seq 1 "$TRIES"); do
  ST=$(aws acm describe-certificate --certificate-arn "$CERT_ARN" --region "$REGION" \
    --query 'Certificate.Status' --output text)
  [ "$ST" = ISSUED ] && break
  case "$ST" in FAILED|VALIDATION_TIMED_OUT|REVOKED|EXPIRED|INACTIVE) die "certificate status $ST" ;; esac
  echo "  [$i] certificate $ST"
  sleep "$PAUSE"
done
[ "$ST" = ISSUED ] || die "certificate still $ST; re-run once DNS validation completes"
echo "certificate ISSUED"

on_listener() {  # how many times CERT_ARN is on the HTTPS:443 listener
  aws elbv2 describe-listener-certificates --listener-arn "$HTTPS_ARN" --region "$REGION" \
    --query "length(Certificates[?CertificateArn=='${CERT_ARN}'])" --output text
}
if [ "$(on_listener)" = 0 ]; then
  aws elbv2 add-listener-certificates --listener-arn "$HTTPS_ARN" --region "$REGION" \
    --certificates "CertificateArn=${CERT_ARN}" >/dev/null
fi
ON=$(on_listener)
[ -n "$ON" ] && [ "$ON" != 0 ] || die "the certificate is not on the HTTPS:443 listener"
echo "certificate on the HTTPS:443 listener"

if [ "$RULE" = "None" ]; then
  printf '[{"Field":"host-header","Values":["%s"]}]' "$DOMAIN" > "$WORK/cond.json"
  printf '[{"Type":"redirect","RedirectConfig":{"Protocol":"HTTPS","Port":"443","StatusCode":"HTTP_301"}}]' > "$WORK/act.json"
  aws elbv2 create-rule --listener-arn "$HTTP_ARN" --region "$REGION" --priority "$PRIORITY" \
    --conditions "file://$WORK/cond.json" --actions "file://$WORK/act.json" >/dev/null
  echo "added the :80 ${DOMAIN} -> HTTPS redirect (priority $PRIORITY)"
else
  echo ":80 redirect for ${DOMAIN} already present"
fi

alias_rr() {  # $1 = record type
  printf '{"Action":"UPSERT","ResourceRecordSet":{"Name":"%s.","Type":"%s","AliasTarget":{"HostedZoneId":"%s","DNSName":"%s.","EvaluateTargetHealth":false}}}' \
    "$DOMAIN" "$1" "$ALB_ZONE" "$ALB_DNS"
}
printf '{"Changes":[%s,%s]}' "$(alias_rr A)" "$(alias_rr AAAA)" > "$WORK/alias.json"
CHANGE_ID=$(change "$WORK/alias.json")
need "$CHANGE_ID" "Route 53 change id"
echo "${DOMAIN} -> ${ALB_DNS} (A + AAAA alias)"
# Look the name up only once Route 53 serves it: an earlier lookup gets "no such name",
# which resolvers then cache for the zone's negative TTL (15 minutes on Route 53).
aws route53 wait resource-record-sets-changed --id "$CHANGE_ID"
echo "records published (INSYNC)"

echo "### verify https://${DOMAIN} (new DNS can take a minute) ###"
OK=""
for i in $(seq 1 "$TRIES"); do
  if BODY=$(curl -fsS -m 10 "https://${DOMAIN}/health" 2>/dev/null) \
     && printf '%s' "$BODY" | grep -q '"status": *"ok"'; then OK=1; break; fi
  echo "  [$i] waiting for https://${DOMAIN}/health"
  sleep "$PAUSE"
done
[ -n "$OK" ] || die "https://${DOMAIN}/health did not answer ok"
CODE=$(curl -s -o /dev/null -m 10 -w '%{http_code}' "https://${DOMAIN}/")
[ "$CODE" = 200 ] || die "https://${DOMAIN}/ answered $CODE, not 200"
CODE=$(curl -s -o /dev/null -m 10 -w '%{http_code}' -X POST -H 'Content-Type: application/json' \
  -d '{"email":"setup-app-domain@example.invalid","password":"not-a-password"}' "https://${DOMAIN}/auth/login")
[ "$CODE" = 401 ] || die "a login with a made-up email answered $CODE, not 401: the database path is not working"
REDIR=$(curl -s -o /dev/null -m 10 -w '%{http_code} %{redirect_url}' "http://${DOMAIN}/")
case "$REDIR" in
  "301 https://${DOMAIN}/"|"301 https://${DOMAIN}:443/") ;;
  *) die "http://${DOMAIN}/ answered '$REDIR', not a redirect to HTTPS" ;;
esac

echo ""
echo "============================================================"
echo " ${DOMAIN} serves the app through ${PROJECT}-alb (HTTPS), verified"
echo " cert:      $CERT_ARN"
echo " way back:  make setup-app-domain ARGS=--remove"
echo "============================================================"
