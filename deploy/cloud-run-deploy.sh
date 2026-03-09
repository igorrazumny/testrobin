#!/bin/bash
# TestRobin Cloud Run deploy — build from origin/main, push to Artifact Registry, gcloud run deploy
# Single instance (min=1, max=1) for WebSocket in-memory state

set -e

# -----------------------------------------------------------------------------
# Configuration
# -----------------------------------------------------------------------------
PROJECT_ID="${TESTROBIN_PROJECT_ID:?set TESTROBIN_PROJECT_ID to the Google Cloud project id}"
REGION="${TESTROBIN_REGION:-us-central1}"
REPO_NAME="${TESTROBIN_REPO_NAME:-coldvault-repo}"
SERVICE_NAME="${TESTROBIN_SERVICE_NAME:-testrobin}"
CUSTOM_DOMAIN="${TESTROBIN_DOMAIN:-testrobin.9robots.ai}"
IMAGE_NAME="${REGION}-docker.pkg.dev/${PROJECT_ID}/${REPO_NAME}/testrobin:latest"

# Cloud Run mounts these from GCP Secret Manager (names, not values)
SM_FLAG=secrets
SM_REFS="COLDVAULT_API_KEY=COLDVAULT_API_KEY:latest"
SM_REFS="${SM_REFS},TESTROBIN_VISION_API_KEY=TESTROBIN_VISION_API_KEY:latest"

# -----------------------------------------------------------------------------
# Path Resolution
# -----------------------------------------------------------------------------
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$PROJECT_ROOT"

TOTAL_START=$(date +%s)

echo "Deploying TestRobin to Cloud Run"
echo "  Project:   $PROJECT_ID"
echo "  Region:    $REGION"
echo "  Service:   $SERVICE_NAME"
echo "  Image:     $IMAGE_NAME"
echo ""

# -----------------------------------------------------------------------------
# 1. Increment Version
# -----------------------------------------------------------------------------
VERSION_FILE="$PROJECT_ROOT/VERSION"
if [ -f "$VERSION_FILE" ]; then
    OLD_VERSION=$(cat "$VERSION_FILE")
    TODAY=$(date +%Y.%m.%d)
    OLD_DATE=$(echo "$OLD_VERSION" | cut -d'.' -f1-3)
    OLD_N=$(echo "$OLD_VERSION" | cut -d'.' -f4)

    if [ "$TODAY" = "$OLD_DATE" ]; then
        NEW_N=$((OLD_N + 1))
    else
        NEW_N=1
    fi
    NEW_VERSION="${TODAY}.${NEW_N}"
    echo "$NEW_VERSION" > "$VERSION_FILE"
    echo "[1/3] Version: $OLD_VERSION -> $NEW_VERSION"
else
    NEW_VERSION=$(date +%Y.%m.%d).1
    echo "$NEW_VERSION" > "$VERSION_FILE"
    echo "[1/3] Version: $NEW_VERSION (created)"
fi

# -----------------------------------------------------------------------------
# 2. Clone from origin/main → Docker Buildx → Push
# -----------------------------------------------------------------------------
echo ""

if ! git fetch origin --quiet; then
    echo "  ERROR: git fetch origin failed."
    exit 1
fi
DEPLOY_SHA=$(git rev-parse origin/main)
DEPLOY_SHORT=$(git rev-parse --short origin/main)
echo "[2/3] Building from origin/main $DEPLOY_SHORT..."

BUILD_START=$(date +%s)

BUILD_DIR=$(mktemp -d)
trap "rm -rf $BUILD_DIR" EXIT
git clone --depth 1 --branch main --single-branch \
    "$(git remote get-url origin)" "$BUILD_DIR" --quiet

cd "$BUILD_DIR"
if ! git fetch --depth 1 origin "$DEPLOY_SHA" --quiet 2>/dev/null; then
    echo "  ERROR: Cannot fetch SHA $DEPLOY_SHORT."
    exit 1
fi
git checkout "$DEPLOY_SHA" --quiet

# Inject bumped VERSION into build context
echo "$NEW_VERSION" > "$BUILD_DIR/VERSION"

cd "$PROJECT_ROOT"

gcloud auth configure-docker ${REGION}-docker.pkg.dev --quiet 2>/dev/null
CACHE_IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${REPO_NAME}/testrobin:cache"
docker buildx build \
    --platform linux/amd64 \
    -t $IMAGE_NAME \
    --cache-from type=registry,ref=$CACHE_IMAGE \
    --cache-to type=registry,ref=$CACHE_IMAGE,mode=max \
    --push \
    "$BUILD_DIR"

BUILD_END=$(date +%s)
BUILD_TIME=$((BUILD_END - BUILD_START))
echo "  Build completed in ${BUILD_TIME}s"

# -----------------------------------------------------------------------------
# 3. Deploy to Cloud Run
# -----------------------------------------------------------------------------
echo ""
echo "[3/3] Deploying to Cloud Run..."
DEPLOY_START=$(date +%s)

gcloud run deploy "$SERVICE_NAME" \
    --project="$PROJECT_ID" \
    --region="$REGION" \
    --image="$IMAGE_NAME" \
    --platform=managed \
    --min-instances=1 \
    --max-instances=1 \
    --memory=1Gi \
    --cpu=1 \
    --timeout=3600 \
    --session-affinity \
    --allow-unauthenticated \
    --set-env-vars="TESTROBIN_ENV=production,TESTROBIN_LOG_LEVEL=info" \
    --set-${SM_FLAG}="$SM_REFS" \
    --quiet

SERVICE_URL=$(gcloud run services describe "$SERVICE_NAME" \
    --project="$PROJECT_ID" \
    --region="$REGION" \
    --format='value(status.url)')

# Ensure custom domain mapping exists (idempotent — skips if already mapped)
if ! gcloud run domain-mappings describe --domain="$CUSTOM_DOMAIN" \
    --region="$REGION" --project="$PROJECT_ID" &>/dev/null; then
    echo "  Mapping $CUSTOM_DOMAIN..."
    gcloud run domain-mappings create \
        --service="$SERVICE_NAME" \
        --domain="$CUSTOM_DOMAIN" \
        --region="$REGION" \
        --project="$PROJECT_ID" \
        --quiet
else
    echo "  Domain $CUSTOM_DOMAIN already mapped"
fi

DEPLOY_END=$(date +%s)
DEPLOY_TIME=$((DEPLOY_END - DEPLOY_START))
echo "  Deployed in ${DEPLOY_TIME}s"
echo "  URL: https://$CUSTOM_DOMAIN"

# -----------------------------------------------------------------------------
# 4. Health Check
# -----------------------------------------------------------------------------
echo ""
echo "Health check..."
# Use Cloud Run service URL for health check (custom domain may not have TLS cert yet)
HEALTH_URL="${SERVICE_URL}/health"

for i in $(seq 1 6); do
    HEALTH=$(curl -s --connect-timeout 5 "$HEALTH_URL" 2>/dev/null || true)
    if echo "$HEALTH" | grep -q '"status":"ok"'; then
        echo "  OK: $HEALTH"
        break
    fi
    if [ "$i" -eq 6 ]; then
        echo "  WARNING: Health check not responding after 30s"
        echo "  Check: gcloud run services logs read $SERVICE_NAME --region=$REGION --project=$PROJECT_ID"
        exit 1
    fi
    echo "  Waiting... (attempt $i/6)"
    sleep 5
done

# -----------------------------------------------------------------------------
# Summary
# -----------------------------------------------------------------------------
TOTAL_END=$(date +%s)
TOTAL_TIME=$((TOTAL_END - TOTAL_START))
echo ""
echo "============================================"
echo "TESTROBIN CLOUD RUN DEPLOY COMPLETE"
echo "============================================"
echo "  Version:    $NEW_VERSION"
echo "  Git SHA:    $DEPLOY_SHORT"
echo "  Build:      ${BUILD_TIME}s"
echo "  Deploy:     ${DEPLOY_TIME}s"
echo "  Total:      ${TOTAL_TIME}s"
echo "  Service:    https://$CUSTOM_DOMAIN"
echo ""
