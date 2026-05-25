#!/bin/bash
# RunRobin Cloud Run deploy — build, push, deploy with env vars preserved
# Target: testrobin service in the configured Google Cloud project (testrobin.9robots.ai)

set -e

# -----------------------------------------------------------------------------
# Configuration
# -----------------------------------------------------------------------------
PROJECT_ID="${RUNROBIN_PROJECT_ID:?set RUNROBIN_PROJECT_ID to the Google Cloud project id}"
REGION="${RUNROBIN_REGION:-us-central1}"
SERVICE_NAME="${RUNROBIN_SERVICE:-testrobin}"
REPO_NAME="${RUNROBIN_REPO_NAME:-coldvault-repo}"
IMAGE_NAME="${REGION}-docker.pkg.dev/${PROJECT_ID}/${REPO_NAME}/${SERVICE_NAME}:latest"

# -----------------------------------------------------------------------------
# Path Resolution
# -----------------------------------------------------------------------------
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
ENV_FILE="$SCRIPT_DIR/cloudrun-env.yaml"
cd "$PROJECT_ROOT"

TOTAL_START=$(date +%s)

echo "Deploying RunRobin to Cloud Run"
echo "  Project:   $PROJECT_ID"
echo "  Service:   $SERVICE_NAME"
echo "  Region:    $REGION"
echo "  Image:     $IMAGE_NAME"
echo ""

# -----------------------------------------------------------------------------
# 1. Increment Version
# -----------------------------------------------------------------------------
# REQ-423: VERSION = YYYY.MM.DD.<short_sha>. The previous stateful disk
# counter broke on `git reset --hard`:
# on every deploy, VERSION was overwritten with the committed-in-main
# value (stale by days), so date_mismatch logic reset suffix to .1 every
# time. Switching to git short SHA: every commit/merge has a unique SHA, so
# every distinct-code deploy gets a unique version. The version directly
# identifies which commit is live. Two deploys of the same commit produce
# the same version — acceptable because nothing changed.
VERSION_FILE="$PROJECT_ROOT/VERSION"
TODAY=$(date +%Y.%m.%d)
SHORT_SHA=$(git -C "$PROJECT_ROOT" rev-parse --short HEAD 2>/dev/null || echo "nogit")
NEW_VERSION="${TODAY}.${SHORT_SHA}"
OLD_VERSION="$(cat "$VERSION_FILE" 2>/dev/null || echo '(none)')"
echo "$NEW_VERSION" > "$VERSION_FILE"
echo "[1/3] Version: $OLD_VERSION -> $NEW_VERSION"

# -----------------------------------------------------------------------------
# 2. Build and Push Docker Image
# -----------------------------------------------------------------------------
echo ""
BUILD_START=$(date +%s)

gcloud auth configure-docker ${REGION}-docker.pkg.dev --quiet 2>/dev/null

docker buildx build \
    --platform linux/amd64 \
    -t "$IMAGE_NAME" \
    --push \
    "$PROJECT_ROOT"

BUILD_END=$(date +%s)
BUILD_TIME=$((BUILD_END - BUILD_START))
echo "[2/3] Build completed in ${BUILD_TIME}s"

# -----------------------------------------------------------------------------
# 3. Deploy to Cloud Run (preserving env vars via --env-vars-file)
# -----------------------------------------------------------------------------
echo ""
echo "[3/3] Deploying to Cloud Run..."
DEPLOY_START=$(date +%s)

CLOUD_SQL_INSTANCE="${PROJECT_ID}:${REGION}:runrobin-db"

DEPLOY_ARGS=(
    gcloud run deploy "$SERVICE_NAME"
    --project="$PROJECT_ID"
    --region="$REGION"
    --image="$IMAGE_NAME"
    --port=8080
    --min-instances=1
    --max-instances=1
    --memory=512Mi
    --cpu=1
    --timeout=3600
    --session-affinity
    --no-cpu-throttling
    --add-cloudsql-instances="$CLOUD_SQL_INSTANCE"
)

# Inject DATABASE_URL from GCP Secret Manager (not hardcoded — read at deploy time)
SM_FLAG="--set-secrets"
SECRETS_BASE="DATABASE_URL=RUNROBIN_DATABASE_URL:latest,COLDVAULT_API_KEY=COLDVAULT_API_KEY:latest,OPENAI_API_KEY=OPENAI_API_KEY:latest,RUNROBIN_JWT_SECRET=RUNROBIN_JWT_SECRET:latest,RUNROBIN_SEED_PASSWORD=RUNROBIN_SEED_PASSWORD:latest"
# REQ-434: EXTRA_SECRETS env var lets `make deploy-qwen` (and any future
# tagged deploy) tack on additional secret-to-env-var mappings without
# editing this script. Format matches gcloud's: ENVNAME=SECRETNAME:latest,...
if [ -n "${EXTRA_SECRETS:-}" ]; then
    DEPLOY_ARGS+=("${SM_FLAG}=${SECRETS_BASE},${EXTRA_SECRETS}")
else
    DEPLOY_ARGS+=("${SM_FLAG}=${SECRETS_BASE}")
fi

# REQ-434: DEPLOY_TAG creates a named revision that gets its own
# preview URL (e.g. https://qwen---testrobin-...run.app) and serves 0%
# of production traffic. Lets us run demo against Qwen3-VL while
# the GPT-5.4 prod revision (testrobin.9robots.ai) keeps serving the
# baseline untouched.
if [ -n "${DEPLOY_TAG:-}" ]; then
    DEPLOY_ARGS+=(--tag="${DEPLOY_TAG}" --no-traffic)
    NO_TRAFFIC=true
    echo "  Tagged deploy: --tag=${DEPLOY_TAG} --no-traffic"
fi

# CRITICAL: Always preserve required env vars. The baseline uses
# --env-vars-file so the YAML stays the source of truth. When EXTRA_ENV_VARS
# is set (qwen path), gcloud forbids combining --env-vars-file with
# --update-env-vars (they are mutually exclusive — the first deploy-qwen run
# returned the gcloud help dump and exit 2). Fix: parse the YAML inline,
# concat with EXTRA_ENV_VARS, ship as a single --set-env-vars list.
if [ -f "$ENV_FILE" ]; then
    # Reject template placeholders
    if grep -q '<' "$ENV_FILE"; then
        echo "  ERROR: $ENV_FILE contains placeholder values (<...>)."
        echo "  Fill in all values before deploying."
        exit 1
    fi
    if [ -n "${EXTRA_ENV_VARS:-}" ]; then
        # Parse YAML → KEY1=val1@@@KEY2=val2 via python3 (no yaml lib needed,
        # the file is flat KEY: VALUE only). Uses gcloud's "^DELIM^" syntax
        # because at least one value (ALLOWED_ORIGINS) contains commas which
        # would otherwise corrupt --set-env-vars's default comma separator.
        # @@@ chosen because it doesn't appear in any current value.
        EXTRA_PARSED=$(python3 - "$ENV_FILE" "$EXTRA_ENV_VARS" <<'PY'
import sys
env_path, extra = sys.argv[1], sys.argv[2]
pairs = []
with open(env_path) as f:
    for line in f:
        line = line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        k, v = line.split(":", 1)
        v = v.strip().strip('"').strip("'")
        pairs.append(f"{k.strip()}={v}")
# EXTRA_ENV_VARS arrives as comma-separated KEY=VAL pairs (no commas inside
# the qwen values), so we can split on , safely. If a future caller needs
# commas in EXTRA_ENV_VARS values, switch to a structured input.
for kv in extra.split(","):
    if "=" in kv:
        pairs.append(kv)
print("^@@@^" + "@@@".join(pairs))
PY
)
        echo "  Inlining env vars from: $ENV_FILE (+ EXTRA_ENV_VARS for tagged deploy)"
        DEPLOY_ARGS+=(--set-env-vars="${EXTRA_PARSED}")
    else
        echo "  Using env vars from: $ENV_FILE"
        DEPLOY_ARGS+=(--env-vars-file="$ENV_FILE")
    fi
else
    echo "  WARNING: No $ENV_FILE found — env vars may be lost!"
    echo "  Create deploy/cloudrun-env.yaml with required vars."
    echo "  Proceeding with --no-traffic to prevent breaking production."
    DEPLOY_ARGS+=(--no-traffic)
    NO_TRAFFIC=true
fi

"${DEPLOY_ARGS[@]}"

DEPLOY_END=$(date +%s)
DEPLOY_TIME=$((DEPLOY_END - DEPLOY_START))
echo "  Deployed in ${DEPLOY_TIME}s"

# -----------------------------------------------------------------------------
# 4. Health Check (skip for --no-traffic deploys)
# -----------------------------------------------------------------------------
SERVICE_URL=$(gcloud run services describe "$SERVICE_NAME" \
    --project="$PROJECT_ID" --region="$REGION" \
    --format='value(status.url)' 2>/dev/null || true)
HEALTH_URL="${SERVICE_URL}/health"

if [ "${NO_TRAFFIC:-false}" = true ]; then
    echo ""
    echo "Skipping health check (--no-traffic deploy)"
else
    echo ""
    echo "Health check: $HEALTH_URL"
    for i in $(seq 1 6); do
        HEALTH=$(curl -s --connect-timeout 5 "$HEALTH_URL" 2>/dev/null || true)
        if echo "$HEALTH" | grep -q '"status":"ok"'; then
            echo "  OK: $HEALTH"
            if ! echo "$HEALTH" | grep -q '"db_mode":true'; then
                echo "  CRITICAL: db_mode is false! Check env vars."
                exit 1
            fi
            break
        fi
        if [ "$i" -eq 6 ]; then
            echo "  WARNING: Health check not responding after 30s"
            exit 1
        fi
        echo "  Waiting... (attempt $i/6)"
        sleep 5
    done
fi

# -----------------------------------------------------------------------------
# Summary
# -----------------------------------------------------------------------------
TOTAL_END=$(date +%s)
TOTAL_TIME=$((TOTAL_END - TOTAL_START))
echo ""
echo "============================================"
echo "RUNROBIN CLOUD RUN DEPLOY COMPLETE"
echo "============================================"
echo "  Version:    $NEW_VERSION"
echo "  Build:      ${BUILD_TIME}s"
echo "  Deploy:     ${DEPLOY_TIME}s"
echo "  Total:      ${TOTAL_TIME}s"
echo "  URL:        ${SERVICE_URL:-https://testrobin.9robots.ai}"
echo ""
