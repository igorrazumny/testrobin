#!/usr/bin/env bash
# REQ-592 "The switch" (criteria 1, 5 and 6 with REQ-594 phase 1): testrobin.ai, www.testrobin.ai and
# architecture.testrobin.ai move from the load balancer (testrobin-alb) to the Amplify website.
# Run it only with authorization; testrobin.ai moves last, so run it at a quiet hour.
#
# What Amplify does to DNS when a name is added (OPERATIONS.md §1d, measured on preview.testrobin.ai):
# it writes its certificate's validation record itself, and it writes the name's own record once,
# seconds after the name is added and before its hosting may answer. A record of the type it wants
# is overwritten (the apex A alias); a record of another type blocks it (www and architecture are
# A/AAAA aliases and it wants a CNAME), and it then waits for us. Disconnecting deletes the records
# it wrote and leaves ours. So www and architecture move by our own Route 53 change once the hosting
# answers for them (no gap), and testrobin.ai is added last (a few minutes of errors, measured here).
#
#   switch-website-domain.sh           the switch; a second run continues where the first stopped
#   switch-website-domain.sh --status  read-only: the Amplify domain and the three names
#   switch-website-domain.sh --back    the way back: the three names to testrobin-alb in one Route 53
#                                      change first, then disconnect and remove the two redirects
set -euo pipefail
REGION=us-east-2
APP_NAME=testrobin-website
BRANCH=prod
DOMAIN=testrobin.ai
WWW=www.testrobin.ai
ARCH=architecture.testrobin.ai
ROUTES="/ /documentation/ /contact/ /architecture/ /robots.txt /sitemap.xml"
TRIES="${SWITCH_TRIES:-120}"   # polls
PAUSE="${SWITCH_PAUSE:-5}"     # seconds between polls: 120 x 5 s = 10 minutes
PY=(python3 -I "$(cd "$(dirname "$0")" && pwd)/switch-website-domain.py")
BACK="the way back: make switch-website-domain ARGS=--back"

die() { echo "FATAL: $*" >&2; exit 1; }
need() { [ -n "${1:-}" ] && [ "$1" != "None" ] || die "${2:-empty value}"; }
code() { curl -s -o /dev/null -m 10 -w '%{http_code} %{redirect_url}' "$@" 2>/dev/null || true; }
ok_health() { curl -fsS -m 10 "$1/health" 2>/dev/null | grep -q '"status": *"ok"'; }
if command -v sha256sum >/dev/null 2>&1; then SUM() { sha256sum "$1" | cut -d' ' -f1; }
else SUM() { shasum -a 256 "$1" | cut -d' ' -f1; }; fi

MODE=apply
[ $# -le 1 ] || die "too many arguments (usage: switch-website-domain.sh [--status|--back])"
case "${1:-}" in
  "") ;;
  --status) MODE=status ;;
  --back) MODE=back ;;
  *) die "unknown argument: $1 (usage: switch-website-domain.sh [--status|--back])" ;;
esac

WORK=$(mktemp -d) || die "mktemp"
trap 'rm -rf "$WORK"' EXIT

ZONE_ID=$(aws route53 list-hosted-zones-by-name --dns-name "$DOMAIN" \
  --query "HostedZones[?Name=='${DOMAIN}.'].Id | [0]" --output text)
need "$ZONE_ID" "Route 53 zone ${DOMAIN}"
ZONE_ID=${ZONE_ID#/hostedzone/}
read -r ALB_DNS ALB_ZONE < <(aws elbv2 describe-load-balancers --names testrobin-alb --region "$REGION" \
  --query 'LoadBalancers[0].[DNSName,CanonicalHostedZoneId]' --output text) || true
need "${ALB_DNS:-}" "load balancer testrobin-alb"
need "${ALB_ZONE:-}" "load balancer hosted zone id"
APP_ID=$(aws amplify list-apps --region "$REGION" --query "apps[?name=='${APP_NAME}'].appId | [0]" --output text)
need "$APP_ID" "Amplify app ${APP_NAME}"

records() {  # reads the zone into $WORK/records.json; prints "<name> <state> <CloudFront name or ->"
  aws route53 list-resource-record-sets --hosted-zone-id "$ZONE_ID" --output json > "$WORK/records.json"
  "${PY[@]}" state "$WORK/records.json" "$ALB_DNS"
}
field() { awk -v n="$1" -v f="$2" '$1 == n { print $f }' <<< "$STATES"; }
domain() {  # prints "<status> <CloudFront name or -> <prefixes>"; "NONE - -" when not connected
  aws amplify list-domain-associations --region "$REGION" --app-id "$APP_ID" --output json \
    --query "domainAssociations[?domainName=='${DOMAIN}'] | [0]" > "$WORK/domain.json"
  "${PY[@]}" domain "$WORK/domain.json"
}
change() {  # $1 = change-batch file; returns once Route 53 serves the change
  local id
  id=$(aws route53 change-resource-record-sets --hosted-zone-id "$ZONE_ID" \
    --change-batch "file://$1" --query 'ChangeInfo.Id' --output text)
  need "$id" "Route 53 change id"
  aws route53 wait resource-record-sets-changed --id "$id"
}
set_rules() {  # $1 = add|remove: our two redirects on the Amplify app; other rules are kept
  aws amplify get-app --region "$REGION" --app-id "$APP_ID" --output json > "$WORK/app.json"
  "${PY[@]}" rules "$WORK/app.json" "$1" > "$WORK/rules.json" \
    || die "the Amplify app has another rule for ${WWW} or ${ARCH}; nothing was changed"
  aws amplify update-app --region "$REGION" --app-id "$APP_ID" --custom-rules "file://$WORK/rules.json" >/dev/null
}

if [ "$MODE" = status ]; then
  echo "Amplify domain ${DOMAIN}: $(domain)"
  records
  exit 0
fi

if [ "$MODE" = back ]; then
  records
  "${PY[@]}" back "$WORK/records.json" "$ALB_DNS" "$ALB_ZONE" > "$WORK/back.json"
  if [ -s "$WORK/back.json" ]; then change "$WORK/back.json"; echo "the three names point at testrobin-alb (served)"; fi
  OK=""
  for i in $(seq 1 "$TRIES"); do
    if ok_health "https://${DOMAIN}"; then OK=1; break; fi
    echo "  [$i] waiting for https://${DOMAIN} to serve the app"; sleep "$PAUSE"
  done
  [ -n "$OK" ] || die "https://${DOMAIN}/health does not answer ok; Amplify was left connected"
  read -r ST _ <<< "$(domain)"
  if [ "$ST" != NONE ]; then
    aws amplify delete-domain-association --region "$REGION" --app-id "$APP_ID" --domain-name "$DOMAIN" >/dev/null
    echo "disconnected ${DOMAIN} from Amplify"
  fi
  set_rules remove
  # Disconnecting deletes the records Amplify wrote. Ours must survive it: check for a minute.
  for i in $(seq 1 12); do
    STATES=$(records)
    "${PY[@]}" back "$WORK/records.json" "$ALB_DNS" "$ALB_ZONE" > "$WORK/back.json"
    if [ -s "$WORK/back.json" ]; then echo "a name lost its record after the disconnect; restoring it"; change "$WORK/back.json"; fi
    sleep "$PAUSE"
  done
  STATES=$(records); echo "$STATES"
  [ "$(grep -c ' alb ' <<< "$STATES")" = 3 ] || die "not every name points at testrobin-alb"
  ok_health "https://${DOMAIN}" || die "https://${DOMAIN}/health does not answer ok"
  echo "Back on testrobin-alb: ${DOMAIN}, ${WWW} and ${ARCH}; Amplify disconnected, redirects removed."
  exit 0
fi

echo "### preconditions (nothing changes unless all of them hold) ###"
command -v dig >/dev/null || die "dig is needed (to see whether the new hosting answers over IPv6)"
SITE="https://${BRANCH}.$(aws amplify get-app --region "$REGION" --app-id "$APP_ID" --query app.defaultDomain --output text)"
for ROUTE in $ROUTES; do
  C=$(code "$SITE$ROUTE"); [ "$C" = "200 " ] || die "$SITE$ROUTE answered '$C', not 200"
done
curl -fsS -m 10 "$SITE/" -o "$WORK/site.html" || die "could not read $SITE/"
SITE_SUM=$(SUM "$WORK/site.html")
ok_health "https://app.${DOMAIN}" || die "https://app.${DOMAIN}/health does not answer ok"
C=$(code "https://app.${DOMAIN}/"); [ "$C" = "200 " ] || die "https://app.${DOMAIN}/ answered '$C', not 200"
STATES=$(records); echo "$STATES"
grep -q ' other ' <<< "$STATES" && die "a name is neither on testrobin-alb nor moved by this script; nothing was changed"
read -r ST DIST _ <<< "$(domain)"
[ "$ST" != FOREIGN ] && [ "$ST" != FAILED ] || die "Amplify's ${DOMAIN} domain is $ST; nothing was changed"
echo "website ${SITE} and app.${DOMAIN} answer; Amplify domain: $ST"

echo "### 1. the redirects for ${WWW} and ${ARCH} ###"
set_rules add
if [ "$ST" = NONE ]; then
  "${PY[@]}" settings www architecture > "$WORK/sub.json"
  aws amplify create-domain-association --region "$REGION" --app-id "$APP_ID" --domain-name "$DOMAIN" \
    --no-enable-auto-sub-domain --sub-domain-settings "file://$WORK/sub.json" >/dev/null
  echo "connected ${DOMAIN} to Amplify with ${WWW} and ${ARCH}"
fi

echo "### 2. ${WWW} and ${ARCH}, once the new hosting answers for them (no gap) ###"
via() { code --connect-to "$1:443:$DIST:443" "https://$1$2"; }  # through the new hosting, before DNS
READY=""
for i in $(seq 1 "$TRIES"); do
  read -r ST DIST _ <<< "$(domain)"
  [ "$ST" != FAILED ] || die "Amplify could not connect ${DOMAIN}; $BACK"
  if [ "$DIST" != "-" ] && [ "$(via "$WWW" /documentation/)" = "301 https://${DOMAIN}/documentation/" ] \
     && [ "$(via "$ARCH" /)" = "301 https://${DOMAIN}/architecture/" ]; then READY=1; break; fi
  echo "  [$i] Amplify: $ST; its hosting does not answer for both names yet"; sleep "$PAUSE"
done
[ -n "$READY" ] || die "the new hosting does not answer for ${WWW} and ${ARCH}; no name was moved. Run again later, or $BACK"
STATES=$(records)
MOVE=()
for n in "$WWW" "$ARCH"; do [ "$(field "$n" 2)" = alb ] && MOVE+=("$n"); done
if [ ${#MOVE[@]} -gt 0 ]; then
  "${PY[@]}" move "$WORK/records.json" "$DIST" "${MOVE[@]}" > "$WORK/move.json"
  change "$WORK/move.json"
  echo "${MOVE[*]} -> ${DIST} (CNAME, served)"
fi

echo "### 3. ${DOMAIN} (the accepted gap starts here) ###"
STATES=$(records)
if [ "$(field "$DOMAIN" 2)" = alb ]; then
  read -r _ _ PREFIXES <<< "$(domain)"
  if [ "$PREFIXES" != "@,architecture,www" ]; then
    "${PY[@]}" settings @ www architecture > "$WORK/sub.json"
    aws amplify update-domain-association --region "$REGION" --app-id "$APP_ID" --domain-name "$DOMAIN" \
      --sub-domain-settings "file://$WORK/sub.json" >/dev/null
    echo "added ${DOMAIN} to Amplify's domain at $(date -u +%H:%M:%SZ)"
  fi
fi
FIRST_ERR=""; SERVED=""
for i in $(seq 1 "$TRIES"); do
  C=$(curl -s -m 10 -o "$WORK/apex.html" -w '%{http_code}' "https://${DOMAIN}/" 2>/dev/null || true)
  if [ "$C" = 200 ] && [ "$(SUM "$WORK/apex.html")" = "$SITE_SUM" ]; then SERVED=$(date +%s); break; fi
  [ "$C" = 200 ] || [ -n "$FIRST_ERR" ] || FIRST_ERR=$(date +%s)
  # If Amplify waits for us instead of moving the record, move it once its hosting answers for it.
  STATES=$(records)
  read -r ST DIST _ <<< "$(domain)"
  if [ "$(field "$DOMAIN" 2)" = alb ] && [ "$ST" = AWAITING_APP_CNAME ] && [ "$(via "$DOMAIN" /)" = "200 " ]; then
    "${PY[@]}" apex4 "$DIST" > "$WORK/apex4.json"; change "$WORK/apex4.json"
    echo "Amplify was waiting; moved ${DOMAIN} -> ${DIST} ourselves"
  fi
  echo "  [$i] ${DOMAIN} answered $C (Amplify: $ST)"; sleep "$PAUSE"
done
[ -n "$SERVED" ] || die "${DOMAIN} does not serve the website after $((TRIES * PAUSE)) s; $BACK"
GAP=0; [ -z "$FIRST_ERR" ] || GAP=$((SERVED - FIRST_ERR))
STATES=$(records)
if [ "$(field "$DOMAIN" 2)" = moving ]; then
  D=$(field "$DOMAIN" 3); V6=no
  [ -z "$(dig +short AAAA "$D" | grep ':' || true)" ] || V6=yes
  "${PY[@]}" apex6 "$WORK/records.json" "$D" "$V6" > "$WORK/apex6.json"; change "$WORK/apex6.json"
  if [ "$V6" = yes ]; then echo "${DOMAIN} IPv6 -> ${D}"; else echo "${DOMAIN} IPv6 record removed: the new hosting has no IPv6 address"; fi
fi

echo "### 4. verify ###"
STATES=$(records); echo "$STATES"
[ "$(grep -c ' moved ' <<< "$STATES")" = 3 ] || die "not every name is moved; $BACK"
for ROUTE in $ROUTES; do
  C=$(code "https://${DOMAIN}${ROUTE}"); [ "$C" = "200 " ] || die "https://${DOMAIN}${ROUTE} answered '$C', not 200 directly; $BACK"
done
curl -fsS -m 10 "https://${DOMAIN}/" -o "$WORK/apex.html" && [ "$(SUM "$WORK/apex.html")" = "$SITE_SUM" ] \
  || die "https://${DOMAIN}/ does not serve the website's index; $BACK"
case "$(code "http://${DOMAIN}/")" in
  "301 https://${DOMAIN}/"|"301 https://${DOMAIN}:443/") ;;
  *) die "http://${DOMAIN}/ does not redirect to HTTPS; $BACK" ;;
esac
[ "$(code "https://${WWW}/documentation/")" = "301 https://${DOMAIN}/documentation/" ] || die "${WWW} does not redirect; $BACK"
[ "$(code "https://${ARCH}/")" = "301 https://${DOMAIN}/architecture/" ] || die "${ARCH} does not redirect; $BACK"
ok_health "https://app.${DOMAIN}" || die "https://app.${DOMAIN}/health stopped answering ok; $BACK"

echo ""
echo "============================================================"
echo " ${DOMAIN} serves the website from Amplify; ${WWW} and ${ARCH} redirect to it"
echo " gap on ${DOMAIN}: ${GAP} s of errors seen from here"
echo " ${BACK}"
echo "============================================================"
