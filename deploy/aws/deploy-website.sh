#!/usr/bin/env bash
# Deploy the static website (website/out) to AWS Amplify Hosting (REQ-592).
# Git-less CLI deploy: create-deployment -> upload zip -> start-deployment,
# poll the job (fail fast on FAILED/CANCELLED), then verify every critical
# route serves 200 and the served index matches the local build. Fail-loud.
# A build in which any file but the Privacy page's names 9robots is refused before
# the upload (REQ-593).
set -euo pipefail

APP_NAME="testrobin-website"
BRANCH="prod"
REGION="us-east-2"
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
OUT="$ROOT/website/out"

[ -d "$OUT" ] || { echo "ERROR: $OUT missing — run 'npm run build' in website/ first" >&2; exit 1; }

# REQ-593: the site presents TestRobin on its own, so no file it serves may name
# 9robots, in any spelling ("9robots", "9Robots", "9 Robots", "9-robots", "Nine Robots").
# The one exception (Privacy page clause, 2026-11-04) is the Privacy page's own files
# under privacy/, which name the company responsible for the data.
# Checked on the files about to be uploaded, before anything touches AWS.
NAMES='(9|nine)[[:space:]_-]*robots'
SEARCH=0; FOUND=$(grep -rliE -- "$NAMES" "$OUT") || SEARCH=$?
case "$SEARCH" in
  0|1) ;;
  *) echo "ERROR: could not search $OUT for 9robots (grep exit $SEARCH)" >&2; exit 1 ;;
esac
OTHERS=""
while IFS= read -r F; do
  [ -n "$F" ] || continue
  case "${F#"$OUT"/}" in
    privacy/*) ;;
    *) OTHERS="$OTHERS$F"$'\n' ;;
  esac
done <<< "$FOUND"
if [ -n "$OTHERS" ]; then
  echo "ERROR: served files name 9robots (REQ-593; only the Privacy page may):" >&2
  printf '%s' "$OTHERS" >&2
  exit 1
fi

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
ZIP="$WORK/site.zip"

# portable sha256
if command -v sha256sum >/dev/null 2>&1; then SHA() { sha256sum "$1" | cut -d' ' -f1; }
else SHA() { shasum -a 256 "$1" | cut -d' ' -f1; }; fi

APP_ID=$(aws amplify list-apps --region "$REGION" \
  --query "apps[?name=='$APP_NAME'].appId | [0]" --output text)
{ [ "$APP_ID" != "None" ] && [ -n "$APP_ID" ]; } || { echo "ERROR: Amplify app '$APP_NAME' not found — one-time setup in OPERATIONS.md" >&2; exit 1; }

( cd "$OUT" && zip -qr "$ZIP" . )
echo "bundle: $(du -h "$ZIP" | cut -f1) from website/out"

read -r JOB_ID UPLOAD_URL < <(aws amplify create-deployment --region "$REGION" \
  --app-id "$APP_ID" --branch-name "$BRANCH" \
  --query "[jobId, zipUploadUrl]" --output text)
{ [ -n "${JOB_ID:-}" ] && [ "$JOB_ID" != "None" ] && [ -n "${UPLOAD_URL:-}" ] && [ "$UPLOAD_URL" != "None" ]; } || { echo "ERROR: create-deployment returned empty jobId/uploadUrl" >&2; exit 1; }
curl -sf -X PUT -H "Content-Type: application/zip" --upload-file "$ZIP" "$UPLOAD_URL"
aws amplify start-deployment --region "$REGION" \
  --app-id "$APP_ID" --branch-name "$BRANCH" --job-id "$JOB_ID" >/dev/null

STATUS=""
for _ in $(seq 1 60); do
  STATUS=$(aws amplify get-job --region "$REGION" --app-id "$APP_ID" \
    --branch-name "$BRANCH" --job-id "$JOB_ID" \
    --query "job.summary.status" --output text) || { echo "ERROR: get-job failed" >&2; exit 1; }
  case "$STATUS" in
    SUCCEED) break ;;
    FAILED|CANCELLED) echo "ERROR: Amplify job $JOB_ID $STATUS" >&2; exit 1 ;;
    ""|None) echo "ERROR: empty job status for $JOB_ID" >&2; exit 1 ;;
  esac
  sleep 5
done
[ "$STATUS" = "SUCCEED" ] || { echo "ERROR: job $JOB_ID timed out (last: $STATUS)" >&2; exit 1; }

DEFAULT_DOMAIN=$(aws amplify get-app --region "$REGION" --app-id "$APP_ID" \
  --query "app.defaultDomain" --output text)
URL="https://$BRANCH.$DEFAULT_DOMAIN"

# Every critical route must serve 200 directly (no redirect) — REQ-592 c.1/c.3.
for ROUTE in "/" "/documentation/" "/contact/" "/architecture/" "/robots.txt" "/sitemap.xml"; do
  CODE=$(curl -s -o /dev/null -w "%{http_code}" "$URL$ROUTE")
  [ "$CODE" = "200" ] || { echo "ERROR: $URL$ROUTE returned $CODE (expected 200)" >&2; exit 1; }
done
# Un-hashed architecture files must revalidate (REQ-592 c.8); its two fonts are kept a year (REQ-593 fonts).
# "|| true": with no header at all, grep fails, and under pipefail the script
# would stop here without the error below.
for ASSET in "/architecture/" "/architecture/styles.css" "/architecture/app.js"; do
  CC=$(curl -sI "$URL$ASSET" | grep -i "^cache-control:" | tr -d "\r" || true)
  echo "$CC" | grep -q "no-cache" || { echo "ERROR: $ASSET Cache-Control is '$CC' (expected no-cache)" >&2; exit 1; }
done
for ASSET in "/architecture/fonts/lato-400.woff2" "/architecture/fonts/lato-700.woff2"; do
  CC=$(curl -sI "$URL$ASSET" | grep -i "^cache-control:" | tr -d "\r" || true)
  echo "$CC" | grep -q "max-age=31536000.*immutable" || { echo "ERROR: $ASSET Cache-Control is '$CC' (expected a year, immutable)" >&2; exit 1; }
done
curl -s -o "$WORK/live_index.html" "$URL/"
[ "$(SHA "$OUT/index.html")" = "$(SHA "$WORK/live_index.html")" ] || { echo "ERROR: served index differs from the local build" >&2; exit 1; }
echo "Deployed + verified: $URL (job $JOB_ID; all routes 200; index hash match)"
