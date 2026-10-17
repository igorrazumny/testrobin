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

http_rule() {  # the :80 redirect rule for DOMAIN, or None
  aws elbv2 describe-rules --listener-arn "$HTTP_ARN" --region "$REGION" \
    --query "Rules[?Conditions[?contains(Values, '${DOMAIN}')]].RuleArn | [0]" --output text
}
RECORDS="ResourceRecordSets[?Name=='${DOMAIN}.' && (Type=='A' || Type=='AAAA')]"

WORK=$(mktemp -d) || die "mktemp"
trap 'rm -rf "$WORK"' EXIT

change() {  # $1 = change-batch file
  aws route53 change-resource-record-sets --hosted-zone-id "$ZONE_ID" \
    --change-batch "file://$1" --query 'ChangeInfo.Id' --output text >/dev/null
}

if [ "$MODE" = remove ]; then
  N=$(aws route53 list-resource-record-sets --hosted-zone-id "$ZONE_ID" \
    --query "length(${RECORDS})" --output text)
  if [ "${N:-0}" != 0 ]; then
    # Delete exactly what is stored, so the batch matches the live records.
    aws route53 list-resource-record-sets --hosted-zone-id "$ZONE_ID" \
      --query "{Changes: ${RECORDS}.{Action: 'DELETE', ResourceRecordSet: @}}" --output json > "$WORK/remove.json"
    change "$WORK/remove.json"
    echo "removed the ${DOMAIN} records ($N)"
  else
    echo "no ${DOMAIN} records to remove"
  fi
  RULE=$(http_rule)
  if [ -n "$RULE" ] && [ "$RULE" != "None" ]; then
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
change "$WORK/validation.json"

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

RULE=$(http_rule)
if [ -z "$RULE" ] || [ "$RULE" = "None" ]; then
  USED=" $(aws elbv2 describe-rules --listener-arn "$HTTP_ARN" --region "$REGION" \
    --query 'Rules[].Priority' --output text | tr '\t\n' '  ') "
  P=11
  while case "$USED" in *" $P "*) true ;; *) false ;; esac; do P=$((P + 1)); done
  printf '[{"Field":"host-header","Values":["%s"]}]' "$DOMAIN" > "$WORK/cond.json"
  printf '[{"Type":"redirect","RedirectConfig":{"Protocol":"HTTPS","Port":"443","StatusCode":"HTTP_301"}}]' > "$WORK/act.json"
  aws elbv2 create-rule --listener-arn "$HTTP_ARN" --region "$REGION" --priority "$P" \
    --conditions "file://$WORK/cond.json" --actions "file://$WORK/act.json" >/dev/null
  echo "added the :80 ${DOMAIN} -> HTTPS redirect (priority $P)"
else
  echo ":80 redirect for ${DOMAIN} already present"
fi

alias_rr() {  # $1 = record type
  printf '{"Action":"UPSERT","ResourceRecordSet":{"Name":"%s.","Type":"%s","AliasTarget":{"HostedZoneId":"%s","DNSName":"%s.","EvaluateTargetHealth":false}}}' \
    "$DOMAIN" "$1" "$ALB_ZONE" "$ALB_DNS"
}
printf '{"Changes":[%s,%s]}' "$(alias_rr A)" "$(alias_rr AAAA)" > "$WORK/alias.json"
change "$WORK/alias.json"
echo "${DOMAIN} -> ${ALB_DNS} (A + AAAA alias)"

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
