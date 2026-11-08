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
# testrobin.ai's IPv6 record leaves the load balancer before testrobin.ai is added, so no IPv6 record
# leads to the load balancer once Amplify has moved the IPv4 record; its checks run over IPv4.
#
#   switch-website-domain.sh           the switch; a second run continues where the first stopped
#   switch-website-domain.sh --status  read-only: the Amplify domain and the three names
#   switch-website-domain.sh --rules   only our rules on the Amplify app (a site already switched); no DNS change
#   switch-website-domain.sh --back    the way back: the three names to testrobin-alb in one Route 53
#                                      change first, then disconnect and remove our rules (the two redirects
#                                      and the not-found page)
set -euo pipefail
REGION=us-east-2
APP_NAME=testrobin-website
BRANCH=prod
DOMAIN=testrobin.ai
WWW=www.testrobin.ai
ARCH=architecture.testrobin.ai
ROUTES="/ /documentation/ /contact/ /architecture/ /privacy/ /robots.txt /sitemap.xml"
LIMIT="${SWITCH_LIMIT:-600}"   # seconds on the clock for each wait: testrobin.ai has 10 minutes (REQ-592)
PAUSE="${SWITCH_PAUSE:-5}"     # seconds between checks
PY=(python3 -I "$(cd "$(dirname "$0")" && pwd)/switch-website-domain.py")
BACK="the way back: make switch-website-domain ARGS=--back"

die() { echo "FATAL: $*" >&2; exit 1; }
need() { [ -n "${1:-}" ] && [ "$1" != "None" ] || die "${2:-empty value}"; }
code() { curl -s -o /dev/null -m 10 -w '%{http_code} %{redirect_url}' "$@" 2>/dev/null || true; }  # a later -m wins
ok_health() { curl -fsS -m "${2:-10}" "$1/health" 2>/dev/null | grep -q '"status": *"ok"'; }
if command -v sha256sum >/dev/null 2>&1; then SUM() { sha256sum "$1" | cut -d' ' -f1; }
else SUM() { shasum -a 256 "$1" | cut -d' ' -f1; }; fi

# A wait ends by its deadline: every request, AWS read and pause inside it is bounded by the time left.
now() { date +%s; }
deadline() { START=$(now); END=$((START + LIMIT)); }
left() { local l=$((END - $(now))); [ "$l" -gt 0 ] && echo "$l" || echo 0; }
cap() { local l; l=$(left); [ "$l" -ge 1 ] || l=1; [ "$l" -lt "$1" ] && echo "$l" || echo "$1"; }  # min($1, left), >= 1
elapsed() { echo $(($(now) - START)); }
pause() { [ "$(left)" -eq 0 ] || sleep "$(cap "$PAUSE")"; }
# An AWS call inside a wait: the whole call, pagination and retries included, is killed when the time
# left runs out (the CLI's own timeouts are per socket, not per call), and none starts after it.
awsb() {
  local l; l=$(left)
  [ "$l" -gt 0 ] || return 124
  AWS_MAX_ATTEMPTS=1 timeout "$l" aws "$@" --cli-connect-timeout "$(cap 10)" --cli-read-timeout "$(cap 10)"
}

MODE=apply
[ $# -le 1 ] || die "too many arguments (usage: switch-website-domain.sh [--status|--back|--rules])"
case "${1:-}" in
  "") ;;
  --status) MODE=status ;;
  --back) MODE=back ;;
  --rules) MODE=rules ;;
  *) die "unknown argument: $1 (usage: switch-website-domain.sh [--status|--back|--rules])" ;;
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
DIST="-"   # the CloudFront name of this app's own testrobin.ai domain, once Amplify has one

records() {  # [awsb]: reads the zone into $WORK/records.json; prints "<name> <state> <CloudFront name or ->"
  "${1:-aws}" route53 list-resource-record-sets --hosted-zone-id "$ZONE_ID" --output json > "$WORK/records.json"
  "${PY[@]}" state "$WORK/records.json" "$ALB_DNS" "$DIST"
}
field() { awk -v n="$1" -v f="$2" '$1 == n { print $f }' <<< "$STATES"; }
domain() {  # [awsb]: prints "<status> <CloudFront name or -> <prefixes>"; "NONE - -" when not connected
  "${1:-aws}" amplify list-domain-associations --region "$REGION" --app-id "$APP_ID" --output json \
    --query "domainAssociations[?domainName=='${DOMAIN}'] | [0]" > "$WORK/domain.json"
  "${PY[@]}" domain "$WORK/domain.json"
}
change() {  # $1 = change-batch file; returns once Route 53 serves the change. With $2 = awsb: bounded, no wait
  local id
  id=$("${2:-aws}" route53 change-resource-record-sets --hosted-zone-id "$ZONE_ID" \
    --change-batch "file://$1" --query 'ChangeInfo.Id' --output text)
  need "$id" "Route 53 change id"
  [ -n "${2:-}" ] || aws route53 wait resource-record-sets-changed --id "$id"
}
set_rules() {  # $1 = add|remove: our rules on the Amplify app (the redirects, the not-found page); others are kept
  aws amplify get-app --region "$REGION" --app-id "$APP_ID" --output json > "$WORK/app.json"
  "${PY[@]}" rules "$WORK/app.json" "$1" > "$WORK/rules.json" \
    || die "the Amplify app already has a different rule for ${WWW}, ${ARCH} or a missing page (/<*>), perhaps one for some visitors only; nothing was changed"
  aws amplify update-app --region "$REGION" --app-id "$APP_ID" --custom-rules "file://$WORK/rules.json" >/dev/null
}

if [ "$MODE" = status ]; then
  D=$(domain); echo "Amplify domain ${DOMAIN}: $D"
  read -r _ DIST _ <<< "$D"
  records
  exit 0
fi

# --rules (REQ-593, 2026-11-08, second): only our rules on the Amplify app (the redirects, the demo, the not-found
# page), for a site already switched; DNS and the domain are not touched. Then the demo address is checked.
if [ "$MODE" = rules ]; then
  set_rules add
  echo "the Amplify app has our rules"
  deadline; OK=""
  while [ "$(left)" -gt 0 ]; do
    if [ "$(code "https://${DOMAIN}/demo")" = "302 https://app.${DOMAIN}/demo" ]; then OK=1; break; fi
    echo "  waiting for https://${DOMAIN}/demo to lead to the demo (+$(elapsed) s)"; pause
  done
  [ -n "$OK" ] || die "https://${DOMAIN}/demo does not lead to https://app.${DOMAIN}/demo after $(elapsed) s"
  echo "https://${DOMAIN}/demo leads to https://app.${DOMAIN}/demo"
  exit 0
fi

if [ "$MODE" = back ]; then
  read -r _ DIST _ <<< "$(domain)"
  records
  "${PY[@]}" back "$WORK/records.json" "$ALB_DNS" "$ALB_ZONE" > "$WORK/back.json"
  if [ -s "$WORK/back.json" ]; then change "$WORK/back.json"; echo "the three names point at testrobin-alb (served)"; fi
  deadline; OK=""
  while [ "$(left)" -gt 0 ]; do
    if ok_health "https://${DOMAIN}" "$(cap 10)"; then OK=1; break; fi
    echo "  waiting for https://${DOMAIN} to serve the app (+$(elapsed) s)"; pause
  done
  [ -n "$OK" ] || die "https://${DOMAIN}/health does not answer ok after $(elapsed) s; Amplify was left connected"
  read -r ST _ <<< "$(domain)"
  if [ "$ST" != NONE ]; then
    aws amplify delete-domain-association --region "$REGION" --app-id "$APP_ID" --domain-name "$DOMAIN" >/dev/null
    echo "disconnected ${DOMAIN} from Amplify"
  fi
  set_rules remove
  # Disconnecting deletes the records Amplify wrote. Ours must survive it: check for a minute.
  for _ in $(seq 1 12); do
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
command -v timeout >/dev/null || die "timeout is needed (it bounds each AWS call near the end by the time left)"
SITE="https://${BRANCH}.$(aws amplify get-app --region "$REGION" --app-id "$APP_ID" --query app.defaultDomain --output text)"
for ROUTE in $ROUTES; do
  C=$(code "$SITE$ROUTE"); [ "$C" = "200 " ] || die "$SITE$ROUTE answered '$C', not 200"
done
curl -fsS -m 10 "$SITE/" -o "$WORK/site.html" || die "could not read $SITE/"
SITE_SUM=$(SUM "$WORK/site.html")
ok_health "https://app.${DOMAIN}" || die "https://app.${DOMAIN}/health does not answer ok"
C=$(code "https://app.${DOMAIN}/"); [ "$C" = "200 " ] || die "https://app.${DOMAIN}/ answered '$C', not 200"
read -r ST DIST _ <<< "$(domain)"
[ "$ST" != FOREIGN ] && [ "$ST" != FAILED ] || die "Amplify's ${DOMAIN} domain is $ST; nothing was changed"
STATES=$(records); echo "$STATES"
! grep -q ' other ' <<< "$STATES" \
  || die "a name points neither at testrobin-alb nor at this app's own Amplify hosting; nothing was changed"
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
via() { local n=$1 p=$2; shift 2; code "$@" --connect-to "$n:443:$DIST:443" "https://$n$p"; }  # the new hosting, before DNS
# The hosting is ready for a name when it answers for it with its certificate: with the redirect, or with
# the site itself. The redirects themselves are checked in step 4.
ready_for() { case "$(via "$1" "$2" -m "$(cap 10)")" in "301 $3"|"200 ") return 0 ;; *) return 1 ;; esac; }
deadline; READY=""
while [ "$(left)" -gt 0 ]; do
  if D=$(domain awsb); then read -r ST DIST _ <<< "$D"; fi
  [ "$ST" != FAILED ] || die "Amplify could not connect ${DOMAIN}; $BACK"
  if [ "$DIST" != "-" ] && ready_for "$WWW" /documentation/ "https://${DOMAIN}/documentation/" \
     && ready_for "$ARCH" / "https://${DOMAIN}/architecture/"; then READY=1; break; fi
  echo "  Amplify: $ST; its hosting does not answer for both names yet (+$(elapsed) s)"; pause
done
[ -n "$READY" ] || die "the new hosting does not answer for ${WWW} and ${ARCH} after $(elapsed) s; no name was moved. Run again later, or $BACK"
STATES=$(records)
MOVE=()
for n in "$WWW" "$ARCH"; do [ "$(field "$n" 2)" = alb ] && MOVE+=("$n"); done
if [ ${#MOVE[@]} -gt 0 ]; then
  "${PY[@]}" move "$WORK/records.json" "$DIST" "${MOVE[@]}" > "$WORK/move.json"
  change "$WORK/move.json"
  echo "${MOVE[*]} -> ${DIST} (CNAME, served)"
fi

echo "### 3. ${DOMAIN} ###"
# Amplify refuses to change its domain until the domain is AVAILABLE, which it becomes some minutes after
# www and architecture point at it (seen live 2026-11-05). Nothing about testrobin.ai changes before that.
read -r ST _ PREFIXES <<< "$(domain)"
if [ "$PREFIXES" != "@,architecture,www" ]; then
  deadline
  while [ "$ST" != AVAILABLE ] && [ "$(left)" -gt 0 ]; do
    [ "$ST" != FAILED ] || die "Amplify could not connect ${DOMAIN}; $BACK"
    echo "  Amplify: $ST; ${DOMAIN} is added once the domain is AVAILABLE (+$(elapsed) s)"; pause
    if [ "$(left)" -gt 0 ] && D=$(domain awsb); then read -r ST _ PREFIXES <<< "$D"; fi
  done
  [ "$ST" = AVAILABLE ] || die "Amplify's domain is still $ST after $(elapsed) s; ${DOMAIN} was not changed. Run again later, or $BACK"
fi
# Its IPv6 record leaves the load balancer first. Once Amplify moves the IPv4 record, no IPv6 record may
# lead to the load balancer: an IPv6-first visitor would keep reaching the old app.
"${PY[@]}" noalb6 "$WORK/records.json" "$ALB_DNS" > "$WORK/noalb6.json"
if [ -s "$WORK/noalb6.json" ]; then
  change "$WORK/noalb6.json"
  echo "${DOMAIN}'s IPv6 record no longer leads to testrobin-alb (served); IPv6 visitors use IPv4 until the move"
fi
STATES=$(records)
deadline   # the accepted gap starts here: the website within LIMIT seconds on the clock, or the run stops
case "$(field "$DOMAIN" 2)" in
  alb|alb4)
    read -r _ _ PREFIXES <<< "$(domain awsb)"
    if [ "$PREFIXES" != "@,architecture,www" ]; then
      "${PY[@]}" settings @ www architecture > "$WORK/sub.json"
      awsb amplify update-domain-association --region "$REGION" --app-id "$APP_ID" --domain-name "$DOMAIN" \
        --sub-domain-settings "file://$WORK/sub.json" >/dev/null \
        || die "adding ${DOMAIN} to Amplify did not finish within the limit ($(elapsed) s of ${LIMIT} s); $BACK"
      echo "added ${DOMAIN} to Amplify's domain at $(date -u +%H:%M:%SZ)"
    fi ;;
esac
FIRST_ERR=""; SERVED=""
while [ "$(left)" -gt 0 ]; do
  C=$(curl -4 -s -m "$(cap 10)" -o "$WORK/apex.html" -w '%{http_code}' "https://${DOMAIN}/" 2>/dev/null || true)
  if [ "$C" = 200 ] && [ "$(SUM "$WORK/apex.html")" = "$SITE_SUM" ]; then SERVED=$(now); break; fi
  [ "$C" = 200 ] || [ -n "$FIRST_ERR" ] || FIRST_ERR=$(now)
  # If Amplify waits for us instead of moving the record, move it once its hosting answers for it.
  if [ "$(left)" -gt 0 ] && STATES=$(records awsb) && [ "$(left)" -gt 0 ] && D=$(domain awsb); then
    read -r ST DIST _ <<< "$D"
    if [ "$(field "$DOMAIN" 2)" = alb4 ] && [ "$ST" = AWAITING_APP_CNAME ] && [ "$(left)" -gt 0 ] \
       && [ "$(via "$DOMAIN" / -m "$(cap 10)")" = "200 " ] && [ "$(left)" -gt 0 ]; then
      "${PY[@]}" apex4 "$DIST" > "$WORK/apex4.json"; change "$WORK/apex4.json" awsb
      echo "Amplify was waiting; moved ${DOMAIN} -> ${DIST} ourselves"
    fi
  fi
  echo "  ${DOMAIN} answered $C (+$(elapsed) s; Amplify: ${ST})"; pause
done
[ -n "$SERVED" ] || die "${DOMAIN} does not serve the website $(elapsed) s after it was added (limit ${LIMIT} s); $BACK"
GAP=0; [ -z "$FIRST_ERR" ] || GAP=$((SERVED - FIRST_ERR))
TOOK=$((SERVED - START))
STATES=$(records)
if [ "$(field "$DOMAIN" 2)" = moved ]; then  # IPv6 follows the new hosting
  V6=no; [ -z "$(dig +short AAAA "$DIST" | grep ':' || true)" ] || V6=yes
  "${PY[@]}" apex6 "$WORK/records.json" "$DIST" "$V6" > "$WORK/apex6.json"
  if [ -s "$WORK/apex6.json" ]; then
    change "$WORK/apex6.json"
    if [ "$V6" = yes ]; then echo "${DOMAIN} IPv6 -> ${DIST}"; else echo "${DOMAIN} IPv6 record removed: the new hosting has no IPv6 address"; fi
  fi
fi

echo "### 4. verify ###"
STATES=$(records); echo "$STATES"
[ "$(grep -c ' moved ' <<< "$STATES")" = 3 ] || die "not every name is moved; $BACK"
for ROUTE in $ROUTES; do
  C=$(code -4 "https://${DOMAIN}${ROUTE}"); [ "$C" = "200 " ] || die "https://${DOMAIN}${ROUTE} answered '$C', not 200 directly; $BACK"
done
curl -4 -fsS -m 10 "https://${DOMAIN}/" -o "$WORK/apex.html" && [ "$(SUM "$WORK/apex.html")" = "$SITE_SUM" ] \
  || die "https://${DOMAIN}/ does not serve the website's index; $BACK"
# An address the site does not have gets its not-found page with 404 at that address: not an empty answer, and
# not a redirect (2026-11-06; curl follows no redirect here, so a redirect shows as its 3xx code).
NF=$(curl -4 -s -m 10 -o "$WORK/missing.html" -w '%{http_code}' "https://${DOMAIN}/no-such-page-$$/" 2>/dev/null || true)
[ "$NF" = 404 ] && [ -s "$WORK/missing.html" ] \
  || die "https://${DOMAIN}/no-such-page-$$/ answered '${NF}' with an empty body or a redirect, not the site's not-found page. Check the Amplify app's not-found rule; nothing else is broken."
case "$(code -4 "http://${DOMAIN}/")" in
  "301 https://${DOMAIN}/"|"301 https://${DOMAIN}:443/") ;;
  *) die "http://${DOMAIN}/ does not redirect to HTTPS; $BACK" ;;
esac
# www and architecture redirect to testrobin.ai. Amplify ignores a rule it cannot use without an error.
deadline; REDIRECTS=""
while [ "$(left)" -gt 0 ]; do
  if [ "$(code -4 -m "$(cap 10)" "https://${WWW}/documentation/")" = "301 https://${DOMAIN}/documentation/" ] \
     && [ "$(code -4 -m "$(cap 10)" "https://${ARCH}/")" = "301 https://${DOMAIN}/architecture/" ]; then REDIRECTS=1; break; fi
  echo "  ${WWW} and ${ARCH} serve the website; waiting for Amplify to turn their redirects on (+$(elapsed) s)"; pause
done
[ -n "$REDIRECTS" ] || die "${WWW} and ${ARCH} serve the website but do not redirect to ${DOMAIN} after $(elapsed) s. Check the Amplify app's redirect rules: a domain rule with a path is ignored. Nothing is broken; $BACK if you want the old state."
ok_health "https://app.${DOMAIN}" || die "https://app.${DOMAIN}/health stopped answering ok; $BACK"

echo ""
echo "============================================================"
echo " ${DOMAIN} serves the website from Amplify; ${WWW} and ${ARCH} redirect to it"
echo " ${DOMAIN} served the website ${TOOK} s after it was added; gap: ${GAP} s of errors seen from here"
echo " ${BACK}"
echo "============================================================"
