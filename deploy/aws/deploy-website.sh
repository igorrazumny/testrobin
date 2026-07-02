#!/usr/bin/env bash
# Deploy the static website (website/out) to AWS Amplify Hosting (REQ-592).
# Git-less CLI deploy: create-deployment -> upload zip -> start-deployment,
# then poll the job and verify the served content hash. Fail-loud everywhere.
set -euo pipefail

APP_NAME="testrobin-website"
BRANCH="prod"
REGION="us-east-2"
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
OUT="$ROOT/website/out"

[ -d "$OUT" ] || { echo "ERROR: $OUT missing — run 'npm run build' in website/ first" >&2; exit 1; }

APP_ID=$(aws amplify list-apps --region "$REGION" \
  --query "apps[?name=='$APP_NAME'].appId | [0]" --output text)
[ "$APP_ID" != "None" ] && [ -n "$APP_ID" ] || { echo "ERROR: Amplify app '$APP_NAME' not found — create it once via setup (see OPERATIONS.md)" >&2; exit 1; }

ZIP=$(mktemp -t trweb).zip
( cd "$OUT" && zip -qr "$ZIP" . )
echo "bundle: $(du -h "$ZIP" | cut -f1) from website/out"

read -r JOB_ID UPLOAD_URL < <(aws amplify create-deployment --region "$REGION" \
  --app-id "$APP_ID" --branch-name "$BRANCH" \
  --query "[jobId, zipUploadUrl]" --output text)
curl -sf -X PUT -H "Content-Type: application/zip" --upload-file "$ZIP" "$UPLOAD_URL"
aws amplify start-deployment --region "$REGION" \
  --app-id "$APP_ID" --branch-name "$BRANCH" --job-id "$JOB_ID" >/dev/null

for i in $(seq 1 60); do
  STATUS=$(aws amplify get-job --region "$REGION" --app-id "$APP_ID" \
    --branch-name "$BRANCH" --job-id "$JOB_ID" \
    --query "job.summary.status" --output text)
  [ "$STATUS" = "SUCCEED" ] && break
  [ "$STATUS" = "FAILED" ] && { echo "ERROR: Amplify job $JOB_ID FAILED" >&2; exit 1; }
  sleep 5
done
[ "$STATUS" = "SUCCEED" ] || { echo "ERROR: Amplify job $JOB_ID did not finish (last: $STATUS)" >&2; exit 1; }

DEFAULT_DOMAIN=$(aws amplify get-app --region "$REGION" --app-id "$APP_ID" \
  --query "app.defaultDomain" --output text)
URL="https://$BRANCH.$DEFAULT_DOMAIN"

# Post-deploy verification: 200 direct (no redirect) + content matches the local build.
CODE=$(curl -s -o /tmp/trweb_live.html -w "%{http_code}" "$URL/")
[ "$CODE" = "200" ] || { echo "ERROR: $URL/ returned $CODE (expected 200, no redirect)" >&2; exit 1; }
LOCAL_HASH=$(shasum -a 256 "$OUT/index.html" | cut -d' ' -f1)
LIVE_HASH=$(shasum -a 256 /tmp/trweb_live.html | cut -d' ' -f1)
[ "$LOCAL_HASH" = "$LIVE_HASH" ] || { echo "ERROR: served index.html differs from the local build" >&2; exit 1; }
rm -f "$ZIP"
echo "Deployed + verified: $URL (job $JOB_ID, index hash match)"
