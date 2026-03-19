#!/bin/bash
# TestRobin deploy — build from origin/main, push to Artifact Registry, SSH to VM
# Deploys as a second container on the ColdVault VM (port 8100)

set -e

# -----------------------------------------------------------------------------
# Configuration
# -----------------------------------------------------------------------------
PROJECT_ID="${TESTROBIN_PROJECT_ID:?set TESTROBIN_PROJECT_ID to the Google Cloud project id}"
REGION="${TESTROBIN_REGION:-us-central1}"
ZONE="${TESTROBIN_ZONE:-us-central1-a}"
VM_NAME="${TESTROBIN_VM_NAME:-coldvault-test-vm}"
REPO_NAME="${TESTROBIN_REPO_NAME:-coldvault-repo}"
IMAGE_NAME="${REGION}-docker.pkg.dev/${PROJECT_ID}/${REPO_NAME}/testrobin:latest"
CONTAINER_NAME="testrobin"

# -----------------------------------------------------------------------------
# Path Resolution
# -----------------------------------------------------------------------------
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$PROJECT_ROOT"

TOTAL_START=$(date +%s)

echo "Deploying TestRobin to ColdVault VM"
echo "  Project:   $PROJECT_ID"
echo "  VM:        $VM_NAME ($ZONE)"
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
    echo "[1/4] Version: $OLD_VERSION -> $NEW_VERSION"
else
    NEW_VERSION=$(date +%Y.%m.%d).1
    echo "$NEW_VERSION" > "$VERSION_FILE"
    echo "[1/4] Version: $NEW_VERSION (created)"
fi

# -----------------------------------------------------------------------------
# 2. Sync secrets (.env)
# -----------------------------------------------------------------------------
echo ""
ENV_FILE="$PROJECT_ROOT/.env"
ENV_CHANGED=false

if [ ! -f "$ENV_FILE" ]; then
    echo "[2/4] WARNING: No local .env file found"
else
    LOCAL_HASH=$(md5 -q "$ENV_FILE" 2>/dev/null || md5sum "$ENV_FILE" | cut -d' ' -f1)
    VM_HASH=$(gcloud compute ssh "$VM_NAME" --zone="$ZONE" --project="$PROJECT_ID" \
        --command="md5sum /app/testrobin/.env 2>/dev/null | cut -d' ' -f1" 2>/dev/null || echo "none")

    if [ "$LOCAL_HASH" != "$VM_HASH" ]; then
        CONFIRM="n"
        if [ -t 0 ]; then
            echo "[2/4] .env changed. Sync to VM? [y/N]"
            read -r CONFIRM
        else
            echo "[2/4] .env changed but running non-interactively — skipping (use --sync-env)"
        fi
        if [ "$CONFIRM" = "y" ] || [ "$CONFIRM" = "Y" ] || [ "${1:-}" = "--sync-env" ]; then
            gcloud compute ssh "$VM_NAME" --zone="$ZONE" --project="$PROJECT_ID" \
                --command="mkdir -p /app/testrobin"
            gcloud compute scp "$ENV_FILE" "$VM_NAME":/app/testrobin/.env \
                --zone="$ZONE" --project="$PROJECT_ID" --quiet
            ENV_CHANGED=true
            echo "  .env updated on VM"
        else
            echo "  .env sync skipped"
        fi
    else
        echo "[2/4] .env unchanged, skipping"
    fi
fi

# -----------------------------------------------------------------------------
# 3. Clone from origin/main → Docker Buildx → Push
# -----------------------------------------------------------------------------
echo ""

if ! git fetch origin --quiet; then
    echo "  ERROR: git fetch origin failed."
    exit 1
fi
DEPLOY_SHA=$(git rev-parse origin/main)
DEPLOY_SHORT=$(git rev-parse --short origin/main)
echo "[3/4] Building from origin/main $DEPLOY_SHORT..."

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

# Inject bumped VERSION into build context (local bump, origin/main checkout)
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
# 4. Deploy via SSH — pull image, restart container on port 8100
# -----------------------------------------------------------------------------
echo ""
echo "[4/4] Deploying to VM via SSH..."
DEPLOY_START=$(date +%s)

gcloud compute ssh "$VM_NAME" --zone="$ZONE" --project="$PROJECT_ID" --command="
    gcloud auth configure-docker ${REGION}-docker.pkg.dev --quiet 2>/dev/null
    echo '  Pulling image...'
    docker pull ${IMAGE_NAME}
    docker stop --time=30 ${CONTAINER_NAME} 2>/dev/null || true
    docker rm ${CONTAINER_NAME} 2>/dev/null || true
    mkdir -p /app/testrobin/data
    echo '  Starting container...'
    docker run -d \
        --name ${CONTAINER_NAME} \
        --restart unless-stopped \
        --log-driver=gcplogs \
        --env-file /app/testrobin/.env \
        -p 8100:8080 \
        -v /app/testrobin/data:/app/data \
        ${IMAGE_NAME}
    docker image prune -f 2>/dev/null || true
"

DEPLOY_END=$(date +%s)
DEPLOY_TIME=$((DEPLOY_END - DEPLOY_START))
echo "  Deployed in ${DEPLOY_TIME}s"

# -----------------------------------------------------------------------------
# 5. Health Check
# -----------------------------------------------------------------------------
echo ""
echo "Health check..."

VM_IP=$(gcloud compute instances describe "$VM_NAME" \
    --zone="$ZONE" --project="$PROJECT_ID" \
    --format='get(networkInterfaces[0].accessConfigs[0].natIP)')
HEALTH_URL="http://${VM_IP}:8100/health"

for i in $(seq 1 6); do
    HEALTH=$(curl -s --connect-timeout 5 "$HEALTH_URL" 2>/dev/null || true)
    if echo "$HEALTH" | grep -q '"status":"ok"'; then
        echo "  OK: $HEALTH"
        break
    fi
    if [ "$i" -eq 6 ]; then
        echo "  WARNING: Health check not responding after 30s"
        echo "  Check: gcloud compute ssh $VM_NAME --zone=$ZONE -- docker logs $CONTAINER_NAME"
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
echo "TESTROBIN DEPLOY COMPLETE"
echo "============================================"
echo "  Version:    $NEW_VERSION"
echo "  Git SHA:    $DEPLOY_SHORT"
echo "  Secrets:    $([ "$ENV_CHANGED" = true ] && echo 'UPDATED' || echo 'unchanged')"
echo "  Build:      ${BUILD_TIME}s"
echo "  Deploy:     ${DEPLOY_TIME}s"
echo "  Total:      ${TOTAL_TIME}s"
echo "  Health:     $HEALTH_URL"
echo ""
