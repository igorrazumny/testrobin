#!/usr/bin/env bash
# REQ-589: bind architecture.testrobin.ai to the AWS ALB over HTTPS.
# Prereq: setup-aws.sh ran (ALB + target group exist); the ACM cert for the
# domain below was requested (DNS validation); and BOTH DNS records are live in
# GoDaddy — the ACM validation CNAME and the `architecture` CNAME -> ALB.
# This script WAITS for the cert to validate, then adds an HTTPS:443 listener and an
# HTTP:80 -> HTTPS redirect (the app serves the page at the subdomain root itself).
# Idempotent: safe to re-run.
#
# ASSUMPTION (REQ-589): testrobin-alb is DEDICATED to testrobin (setup-aws.sh
# creates it for this app only), so the describe-rules / fixed-priority-10 logic below
# does not need to scope against other tenants' rules. If this ALB ever becomes shared,
# add host-header conditions to the describe-rules queries and pick a free priority.
set -uo pipefail
REGION=us-east-2
PROJECT=testrobin
DOMAIN=architecture.testrobin.ai
ARCH_PATH=/architecture/

die() { echo "FATAL: $*" >&2; exit 1; }
need() { [ -n "${1:-}" ] && [ "$1" != "None" ] || die "${2:-empty value}"; }

CERT_ARN=$(aws acm list-certificates --region "$REGION" \
  --query "CertificateSummaryList[?DomainName=='${DOMAIN}'].CertificateArn | [0]" --output text)
if [ -z "$CERT_ARN" ] || [ "$CERT_ARN" = "None" ]; then
  echo "### no ACM cert for ${DOMAIN} — requesting one (DNS validation) ###"
  CERT_ARN=$(aws acm request-certificate --domain-name "$DOMAIN" --validation-method DNS \
    --region "$REGION" --tags Key=project,Value="$PROJECT" Key=req,Value=REQ-589 \
    --query CertificateArn --output text) || die "request-certificate failed"
  sleep 5
  ALB_DNS=$(aws elbv2 describe-load-balancers --names "${PROJECT}-alb" --region "$REGION" --query 'LoadBalancers[0].DNSName' --output text 2>/dev/null)
  echo ""
  echo ">>> Add these DNS records (GoDaddy), then re-run this script <<<"
  echo "1) cert validation (CNAME):"
  aws acm describe-certificate --certificate-arn "$CERT_ARN" --region "$REGION" \
    --query 'Certificate.DomainValidationOptions[0].ResourceRecord.{name:Name,type:Type,value:Value}' --output table
  echo "2) the subdomain (CNAME):  ${DOMAIN}  ->  ${ALB_DNS:-<run setup-aws.sh first>}"
  exit 0
fi
echo "cert: $CERT_ARN"

echo "### wait for cert validation (DNS-validated; needs the validation CNAME live) ###"
ST=""
for i in $(seq 1 60); do
  ST=$(aws acm describe-certificate --certificate-arn "$CERT_ARN" --region "$REGION" --query 'Certificate.Status' --output text)
  echo "  [$i] status=$ST"
  [ "$ST" = "ISSUED" ] && break
  if [ "$ST" = "FAILED" ] || [ "$ST" = "VALIDATION_TIMED_OUT" ] || [ "$ST" = "REVOKED" ]; then
    die "cert status=$ST — check the validation CNAME in DNS"
  fi
  sleep 20
done
[ "$ST" = "ISSUED" ] || die "cert still $ST after ~20 min; re-run once DNS has propagated"

ALB_ARN=$(aws elbv2 describe-load-balancers --names "${PROJECT}-alb" --region "$REGION" --query 'LoadBalancers[0].LoadBalancerArn' --output text)
need "$ALB_ARN" "ALB"
TG_ARN=$(aws elbv2 describe-target-groups --names "${PROJECT}-tg" --region "$REGION" --query 'TargetGroups[0].TargetGroupArn' --output text)
need "$TG_ARN" "target group"

echo "### ALB security group — allow :443 inbound (setup-aws.sh only opened :80) ###"
ALB_SG=$(aws elbv2 describe-load-balancers --load-balancer-arns "$ALB_ARN" --region "$REGION" --query 'LoadBalancers[0].SecurityGroups[0]' --output text)
need "$ALB_SG" "ALB security group"
aws ec2 authorize-security-group-ingress --group-id "$ALB_SG" --protocol tcp --port 443 --cidr 0.0.0.0/0 --region "$REGION" >/dev/null 2>&1 \
  && echo "  alb :443 opened" || echo "  alb :443 already open"

echo "### HTTPS:443 listener ###"
HTTPS_ARN=$(aws elbv2 describe-listeners --load-balancer-arn "$ALB_ARN" --region "$REGION" --query "Listeners[?Port==\`443\`].ListenerArn | [0]" --output text 2>/dev/null)
if [ -z "$HTTPS_ARN" ] || [ "$HTTPS_ARN" = "None" ]; then
  HTTPS_ARN=$(aws elbv2 create-listener --load-balancer-arn "$ALB_ARN" --protocol HTTPS --port 443 \
    --certificates "CertificateArn=${CERT_ARN}" \
    --ssl-policy ELBSecurityPolicy-TLS13-1-2-2021-06 \
    --default-actions "Type=forward,TargetGroupArn=${TG_ARN}" \
    --region "$REGION" --query 'Listeners[0].ListenerArn' --output text) || die "create HTTPS listener failed"
  echo "created HTTPS:443 listener"
else
  aws elbv2 add-listener-certificates --listener-arn "$HTTPS_ARN" --certificates "CertificateArn=${CERT_ARN}" --region "$REGION" >/dev/null 2>&1 || true
  echo "HTTPS:443 listener exists"
fi
need "$HTTPS_ARN" "HTTPS listener arn"

COND_F=$(mktemp) || die "mktemp"
ACT_F=$(mktemp) || die "mktemp"
trap 'rm -f "$COND_F" "$ACT_F"' EXIT

# NOTE: no :443 path rule needed. The app (backend.asgi) serves the architecture
# page at the ROOT of architecture.* (clean URL — no /architecture/ suffix), so the
# :443 default action (forward to the target group) is all that's required. If an
# OLD root->/architecture/ redirect rule exists from an earlier version, remove it:
# host-scoped so this stays correct after testrobin.ai joins the ALB (REQ-587 cutover)
OLD443=$(aws elbv2 describe-rules --listener-arn "$HTTPS_ARN" --region "$REGION" \
  --query "Rules[?Conditions[?contains(Values, '${DOMAIN}')] && Actions[?RedirectConfig.Path=='${ARCH_PATH}']].RuleArn | [0]" --output text 2>/dev/null)
if [ -n "$OLD443" ] && [ "$OLD443" != "None" ]; then
  aws elbv2 delete-rule --rule-arn "$OLD443" --region "$REGION" >/dev/null \
    && echo "removed obsolete :443 root->${ARCH_PATH} redirect (app now serves at root)"
fi

echo "### :80 rule — ${DOMAIN} -> HTTPS (same path) ###"
HTTP_ARN=$(aws elbv2 describe-listeners --load-balancer-arn "$ALB_ARN" --region "$REGION" --query "Listeners[?Port==\`80\`].ListenerArn | [0]" --output text)
if [ -n "$HTTP_ARN" ] && [ "$HTTP_ARN" != "None" ]; then
  HAVE80=$(aws elbv2 describe-rules --listener-arn "$HTTP_ARN" --region "$REGION" \
    --query "Rules[?Conditions[?contains(Values, '${DOMAIN}')] && Actions[?RedirectConfig.Protocol=='HTTPS']].RuleArn | [0]" --output text 2>/dev/null)
  if [ -z "$HAVE80" ] || [ "$HAVE80" = "None" ]; then
    printf '[{"Field":"host-header","Values":["%s"]}]' "$DOMAIN" > "$COND_F"
    # omit Host/Path/Query — ALB defaults preserve them; only force Protocol+Port.
    # (a literal Path:"#{path}" is rejected by CreateRule; omitting it is the canonical http->https redirect.)
    printf '[{"Type":"redirect","RedirectConfig":{"Protocol":"HTTPS","Port":"443","StatusCode":"HTTP_301"}}]' > "$ACT_F"
    aws elbv2 create-rule --listener-arn "$HTTP_ARN" --region "$REGION" --priority 10 \
      --conditions "file://${COND_F}" --actions "file://${ACT_F}" >/dev/null \
      && echo "  added :80 ${DOMAIN} -> HTTPS redirect" || echo "  (could not add :80 rule — priority 10 in use?)"
  else
    echo "  :80 redirect rule already present"
  fi
fi

echo ""
echo "============================================================"
echo " architecture.testrobin.ai bound on AWS (HTTPS)"
echo " cert:   $CERT_ARN (ISSUED)"
echo " test:   https://${DOMAIN}  (served at root by backend.asgi; also at ${ARCH_PATH})"
echo " NOTE:   page is noindex until the REQ-589 backlog items are done."
echo "============================================================"
