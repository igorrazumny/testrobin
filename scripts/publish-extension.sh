#!/usr/bin/env bash
# REQ-531: build + sign + publish the testrobin extension as an auto-updating CRX.
#
# Flow:
#   1. Read manifest version locally.
#   2. Fetch currently-published version from gs://xrobin-extension-updates/updates.xml.
#   3. HARD ASSERT: local version is strictly greater than published version.
#   4. Stream signing key from Secret Manager to a private tmpfile.
#   5. Stage only the allowlisted extension files into a temp dir (no .git, .DS_Store, etc).
#   6. Invoke Chrome --pack-extension with an isolated profile.
#   7. Verify the produced CRX starts with the Cr24 magic bytes.
#   8. Upload CRX first, then updates.xml.
#
# Inputs (env-overridable):
#   CHROME_BIN — path to Chrome binary (default: macOS canonical path, then PATH fallbacks).
#   PROJECT    — GCP project (default: nr-5334nd4c7-prod).
#   BUCKET     — GCS bucket (default: xrobin-extension-updates).
#   SECRET     — Secret Manager secret name (default: testrobin-extension-signing-key).
#
# Hardening:
#   - set -euo pipefail + set +x (no key leakage via shell trace).
#   - ulimit -c 0 (no core dumps that could capture the key).
#   - umask 077 (any new files we create are 600/700 by default).
#   - Key tmpfile lives in a mode-700 mktemp -d parent dir; cleanup via trap.
#   - Provenance: logs Chrome version + CRX sha256 to stderr.

set -euo pipefail
set +x
ulimit -c 0
umask 077

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
EXT_DIR="$REPO_ROOT/extension"
DIST_DIR="$REPO_ROOT/dist"
PROJECT="${PROJECT:-nr-5334nd4c7-prod}"
BUCKET="${BUCKET:-xrobin-extension-updates}"
SECRET="${SECRET:-testrobin-extension-signing-key}"
APP_ID="ojakfopibileekajggookmepjikdijbo"

# Cleanup vars + trap. Set early so any subsequent failure cleans up.
KEY_DIR=""
STAGE_DIR=""
PROFILE_DIR=""
cleanup() {
    [ -n "${KEY_DIR:-}" ] && [ -d "$KEY_DIR" ] && rm -rf "$KEY_DIR"
    [ -n "${STAGE_DIR:-}" ] && [ -d "$STAGE_DIR" ] && rm -rf "$STAGE_DIR"
    [ -n "${PROFILE_DIR:-}" ] && [ -d "$PROFILE_DIR" ] && rm -rf "$PROFILE_DIR"
}
trap cleanup EXIT

# --- Dependency check ---
for dep in python3 mktemp gsutil gcloud; do
    if ! command -v "$dep" >/dev/null 2>&1; then
        echo "❌ REQ-531: required dependency '$dep' not on PATH" >&2
        exit 1
    fi
done

# --- Locate Chrome binary ---
CHROME_BIN="${CHROME_BIN:-/Applications/Google Chrome.app/Contents/MacOS/Google Chrome}"
if [ ! -x "$CHROME_BIN" ]; then
    CHROME_BIN="$(command -v google-chrome || command -v google-chrome-stable || command -v chromium || true)"
fi
if [ -z "${CHROME_BIN:-}" ] || [ ! -x "$CHROME_BIN" ]; then
    echo "❌ REQ-531: Chrome binary not found. Set CHROME_BIN env var or install Chrome." >&2
    exit 1
fi
echo "Chrome: $("$CHROME_BIN" --version 2>&1 | head -1)" >&2

# --- Local manifest version ---
if [ ! -f "$EXT_DIR/manifest.json" ]; then
    echo "❌ REQ-531: $EXT_DIR/manifest.json not found" >&2
    exit 1
fi
LOCAL_VER=$(python3 -c "import json; print(json.load(open('$EXT_DIR/manifest.json'))['version'])")
echo "Local manifest version: $LOCAL_VER" >&2

# --- Remote (currently-published) version via gsutil ---
# Parse via xml.etree.ElementTree to avoid the heredoc-quoting hell of regex.
REMOTE_XML=$(gsutil cat "gs://${BUCKET}/updates.xml" 2>/dev/null || echo "")
PUBLISHED_VER=""
if [ -n "$REMOTE_XML" ]; then
    PUBLISHED_VER=$(echo "$REMOTE_XML" | python3 -c "
import sys, xml.etree.ElementTree as ET
try:
    root = ET.fromstring(sys.stdin.read())
    # updatecheck is namespaced; use local-name() via iter.
    for el in root.iter():
        if el.tag.endswith('}updatecheck') or el.tag == 'updatecheck':
            print(el.attrib.get('version', ''))
            break
except Exception as e:
    print('', file=sys.stderr)
")
fi

# --- Version-bump assertion: local > remote (Chrome's 4-tuple semantics) ---
python3 - << PYEOF
import sys
local = "$LOCAL_VER"
published = "$PUBLISHED_VER"

def parse(v):
    if not v:
        return None
    try:
        parts = [int(x) for x in v.split(".")]
    except ValueError:
        print(f"❌ REQ-531: version '{v}' is not a numeric dot-separated string.", file=sys.stderr)
        sys.exit(2)
    # Chrome uses 4-tuple semantics: pad to 4 with zeros (REQ-531).
    while len(parts) < 4:
        parts.append(0)
    if len(parts) > 4:
        print(f"❌ REQ-531: version '{v}' has more than 4 components (Chrome accepts max 4).", file=sys.stderr)
        sys.exit(2)
    return tuple(parts)

l = parse(local)
p = parse(published)

if p is None:
    print(f"✓ First publish — local version {local} accepted.", file=sys.stderr)
elif l <= p:
    print(f"❌ REQ-531: local manifest version {local} is NOT strictly greater than published {published}.", file=sys.stderr)
    print("Chrome silently ignores non-greater versions. Bump extension/manifest.json 'version' AND extension/content.js __testrobin_version.", file=sys.stderr)
    sys.exit(1)
else:
    print(f"✓ Version bump: {published} → {local}", file=sys.stderr)
PYEOF

# --- Stream signing key from Secret Manager to a private tmpfile ---
KEY_DIR="$(mktemp -d -t xrobin-ext-key-XXXXXX)"
chmod 700 "$KEY_DIR"
KEY_TMP="$KEY_DIR/key.pem"
gcloud secrets versions access latest \
    --secret $SECRET --project $PROJECT \
    --quiet > "$KEY_TMP" 2>/dev/null
chmod 600 "$KEY_TMP"
if [ ! -s "$KEY_TMP" ]; then
    echo "❌ REQ-531: failed to read signing key from Secret Manager" >&2
    exit 1
fi

# --- Stage extension files into a temp dir (explicit allowlist) ---
# This prevents Chrome --pack-extension from shipping .git/.DS_Store/.env/_metadata.
STAGE_DIR="$(mktemp -d -t xrobin-ext-stage-XXXXXX)"
chmod 700 "$STAGE_DIR"

# Allowlist mirrors scripts/package-extension-zip.sh's whitelist.
ALLOWED_FILES=(
    manifest.json
    background.js
    content.js
    popup.html
    popup.js
)
ALLOWED_DIRS=(
    icons
)

for f in "${ALLOWED_FILES[@]}"; do
    if [ ! -f "$EXT_DIR/$f" ]; then
        echo "❌ REQ-531: required extension file missing: extension/$f" >&2
        exit 1
    fi
    cp "$EXT_DIR/$f" "$STAGE_DIR/$f"
done
for d in "${ALLOWED_DIRS[@]}"; do
    if [ -d "$EXT_DIR/$d" ]; then
        cp -R "$EXT_DIR/$d" "$STAGE_DIR/$d"
    fi
done

# --- Pack via Chrome with an isolated profile ---
PROFILE_DIR="$(mktemp -d -t xrobin-ext-profile-XXXXXX)"
chmod 700 "$PROFILE_DIR"

"$CHROME_BIN" \
    --pack-extension="$STAGE_DIR" \
    --pack-extension-key="$KEY_TMP" \
    --user-data-dir="$PROFILE_DIR" \
    --no-first-run \
    --no-default-browser-check \
    >/dev/null 2>&1

# Chrome writes the CRX adjacent to the staged dir: <STAGE_DIR>.crx
PACKED_CRX="${STAGE_DIR}.crx"
if [ ! -f "$PACKED_CRX" ]; then
    echo "❌ REQ-531: Chrome --pack-extension produced no CRX at $PACKED_CRX" >&2
    exit 1
fi

# --- Verify magic bytes (Cr24 + version=3) before upload ---
MAGIC=$(head -c 4 "$PACKED_CRX")
if [ "$MAGIC" != "Cr24" ]; then
    echo "❌ REQ-531: produced file is not a CRX (magic=$MAGIC, expected Cr24)" >&2
    exit 1
fi
# CRX version is bytes 4-7 as little-endian uint32. Read first 8 bytes, parse.
CRX_VERSION=$(python3 -c "
import struct
with open('$PACKED_CRX', 'rb') as f:
    f.seek(4)
    print(struct.unpack('<I', f.read(4))[0])
")
if [ "$CRX_VERSION" != "3" ]; then
    echo "❌ REQ-531: produced CRX is version $CRX_VERSION, expected 3" >&2
    exit 1
fi

# Move to dist with the canonical filename + cleanup the staged .crx artifact.
mkdir -p "$DIST_DIR"
CRX="$DIST_DIR/testrobin-${LOCAL_VER}.crx"
mv "$PACKED_CRX" "$CRX"

# Provenance log (no determinism, so log inputs+outputs).
CRX_SHA=$(shasum -a 256 "$CRX" | awk '{print $1}')
echo "CRX: $CRX (${CRX_SHA})" >&2

# Cleanup key + stage + profile early. The trap is belt-and-suspenders.
rm -rf "$KEY_DIR" "$STAGE_DIR" "$PROFILE_DIR"
KEY_DIR=""; STAGE_DIR=""; PROFILE_DIR=""

# --- Upload: CRX first (immutable), then updates.xml (cache-control: 5min) ---
CRX_URL="https://storage.googleapis.com/${BUCKET}/testrobin-${LOCAL_VER}.crx"

echo "Uploading CRX → ${CRX_URL}" >&2
gsutil -h "Cache-Control:public,max-age=31536000,immutable" \
    cp "$CRX" "gs://${BUCKET}/testrobin-${LOCAL_VER}.crx" >&2

cat > "$DIST_DIR/updates.xml" << XML
<?xml version='1.0' encoding='UTF-8'?>
<gupdate xmlns='http://www.google.com/update2/response' protocol='2.0'>
  <app appid='${APP_ID}'>
    <updatecheck codebase='${CRX_URL}' version='${LOCAL_VER}' />
  </app>
</gupdate>
XML

echo "Uploading updates.xml" >&2
gsutil -h "Cache-Control:max-age=300, no-cache" \
    cp "$DIST_DIR/updates.xml" "gs://${BUCKET}/updates.xml" >&2

echo "" >&2
echo "✓ Published testrobin v${LOCAL_VER}" >&2
echo "  CRX URL:  ${CRX_URL}" >&2
echo "  XML URL:  https://storage.googleapis.com/${BUCKET}/updates.xml" >&2
echo "  CRX hash: ${CRX_SHA}" >&2
