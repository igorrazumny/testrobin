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
# APP_ID is derived from the public key embedded in extension/manifest.json
# (`key` field). If that key is ever rotated, this constant MUST change to
# match the new extension ID — see the operations guide,
# "Signing-key rotation". A key rotation is a destructive event that
# requires reinstall-everywhere; treat APP_ID as long-lived alongside it.
APP_ID="ojakfopibileekajggookmepjikdijbo"

# Cleanup vars + trap. Set early so any subsequent failure cleans up.
# Include stderr-capture tmpfiles so an early-exit
# (signal, set -e abort) doesn't leak them in /tmp.
KEY_DIR=""
STAGE_DIR=""
PROFILE_DIR=""
GSUTIL_STDERR=""
GCLOUD_STDERR=""
CHROME_STDERR=""
cleanup() {
    [ -n "${KEY_DIR:-}" ] && [ -d "$KEY_DIR" ] && rm -rf "$KEY_DIR"
    [ -n "${STAGE_DIR:-}" ] && [ -d "$STAGE_DIR" ] && rm -rf "$STAGE_DIR"
    [ -n "${PROFILE_DIR:-}" ] && [ -d "$PROFILE_DIR" ] && rm -rf "$PROFILE_DIR"
    [ -n "${GSUTIL_STDERR:-}" ] && [ -f "$GSUTIL_STDERR" ] && rm -f "$GSUTIL_STDERR"
    [ -n "${GCLOUD_STDERR:-}" ] && [ -f "$GCLOUD_STDERR" ] && rm -f "$GCLOUD_STDERR"
    [ -n "${CHROME_STDERR:-}" ] && [ -f "$CHROME_STDERR" ] && rm -f "$CHROME_STDERR"
}
trap cleanup EXIT

# --- Dependency check ---
for dep in python3 mktemp gsutil gcloud; do
    if ! command -v "$dep" >/dev/null 2>&1; then
        echo "❌ REQ-531: required dependency '$dep' not on PATH" >&2
        exit 1
    fi
done
# Shasum/sha256sum are explicit deps for the provenance log.
# Choose the available command into SHASUM_CMD so the actual sha-256 call later
# uses the one we confirmed exists (was previously hard-coded `shasum -a 256`
# which fails on Linux without the macOS-style wrapper).
if command -v shasum >/dev/null 2>&1; then
    SHASUM_CMD="shasum -a 256"
elif command -v sha256sum >/dev/null 2>&1; then
    SHASUM_CMD="sha256sum"
else
    echo "❌ REQ-531: need either 'shasum' (macOS) or 'sha256sum' (Linux) for CRX provenance" >&2
    exit 1
fi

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
LOCAL_VER=$(REQ531_MANIFEST="$EXT_DIR/manifest.json" python3 -c "
import json, os
print(json.load(open(os.environ['REQ531_MANIFEST']))['version'])
")
echo "Local manifest version: $LOCAL_VER" >&2

# Assert content.js __testrobin_version matches the
# manifest version. The two versions are bumped by hand; drift breaks the
# REQ-470 ping/pong skew detection silently. Catch it before publish.
CONTENT_VER=$(grep -oE '__testrobin_version = "[^"]+"' "$EXT_DIR/content.js" \
    | head -1 | sed -E 's/.*"([^"]+)".*/\1/' || true)
if [ -z "$CONTENT_VER" ]; then
    echo "❌ REQ-531: could not extract __testrobin_version from $EXT_DIR/content.js" >&2
    exit 1
fi
if [ "$CONTENT_VER" != "$LOCAL_VER" ]; then
    echo "❌ REQ-531: extension/content.js __testrobin_version ($CONTENT_VER) does not match manifest.json version ($LOCAL_VER)." >&2
    echo "Bump BOTH together; the REQ-470 ping/pong skew detector reports content.js's value." >&2
    exit 1
fi

# --- Remote (currently-published) version via gsutil ---
# Use `gsutil stat` for existence check (explicit, returns
# non-zero on not-found) instead of grepping gsutil cat's stderr for substrings
# like "NotFound" which can change across gsutil versions.
GSUTIL_STDERR="$(mktemp -t xrobin-gsutil-stderr-XXXXXX)"
PUBLISHED_VER=""
if gsutil stat "gs://${BUCKET}/updates.xml" >/dev/null 2>"$GSUTIL_STDERR"; then
    REMOTE_XML="$(gsutil cat "gs://${BUCKET}/updates.xml" 2>"$GSUTIL_STDERR")" || {
        echo "❌ REQ-531: gsutil cat failed on existing updates.xml:" >&2
        cat "$GSUTIL_STDERR" >&2
        rm -f "$GSUTIL_STDERR"
        exit 1
    }
    PUBLISHED_VER="$(echo "$REMOTE_XML" | python3 -c "
import sys, xml.etree.ElementTree as ET
xml_text = sys.stdin.read()
try:
    root = ET.fromstring(xml_text)
except ET.ParseError as e:
    print(f'REQ-531: remote updates.xml is malformed: {e}', file=sys.stderr)
    sys.exit(3)
for el in root.iter():
    if el.tag.endswith('}updatecheck') or el.tag == 'updatecheck':
        v = el.attrib.get('version', '')
        if not v:
            print('REQ-531: updatecheck tag has no version attribute', file=sys.stderr)
            sys.exit(3)
        print(v)
        sys.exit(0)
print('REQ-531: updates.xml has no <updatecheck> element', file=sys.stderr)
sys.exit(3)
")" || {
        echo "❌ REQ-531: failed to parse remote updates.xml (see error above)" >&2
        rm -f "$GSUTIL_STDERR"
        exit 1
    }
else
    echo "✓ No updates.xml in bucket — this is the first publish." >&2
fi
rm -f "$GSUTIL_STDERR"

# --- Version-bump assertion: local > remote (Chrome's 4-tuple semantics) ---
# Pass versions via env vars, not shell-interpolation
# into a Python heredoc (was a shell-injection vector). The 'PYEOF' marker
# is single-quoted so the heredoc body is literal Python — no $ expansion.
REQ531_LOCAL_VER="$LOCAL_VER" \
REQ531_PUBLISHED_VER="$PUBLISHED_VER" \
python3 - << 'PYEOF'
import os, sys

local = os.environ['REQ531_LOCAL_VER']
published = os.environ['REQ531_PUBLISHED_VER']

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
# Capture gcloud stderr to a temp file; cat on failure so the
# real error (auth, IAM, missing secret, network) is visible.
KEY_DIR="$(mktemp -d -t xrobin-ext-key-XXXXXX)"
chmod 700 "$KEY_DIR"
KEY_TMP="$KEY_DIR/key.pem"
GCLOUD_STDERR="$(mktemp -t xrobin-gcloud-stderr-XXXXXX)"
if ! gcloud secrets versions access latest \
        --secret $SECRET --project $PROJECT \
        --quiet > "$KEY_TMP" 2>"$GCLOUD_STDERR"; then
    echo "❌ REQ-531: gcloud secrets versions access failed:" >&2
    cat "$GCLOUD_STDERR" >&2
    rm -f "$GCLOUD_STDERR"
    exit 1
fi
rm -f "$GCLOUD_STDERR"
chmod 600 "$KEY_TMP"
if [ ! -s "$KEY_TMP" ]; then
    echo "❌ REQ-531: signing key fetched from Secret Manager is empty" >&2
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

# Warn (don't fail) if extension/ has files that
# weren't on the allowlist. They WILL NOT ship to users because we only
# copy allowlisted entries — but the warning surfaces accidental leftover
# files (a half-deleted feature, a stale build artifact, an editor backup)
# so they don't silently drift away from what's actually in production.
EXPECTED_PATTERN="$(printf '%s\n' "${ALLOWED_FILES[@]}" "${ALLOWED_DIRS[@]}" | paste -sd'|' -)"
UNEXPECTED=$(ls "$EXT_DIR" 2>/dev/null | grep -vE "^($EXPECTED_PATTERN)$" || true)
if [ -n "$UNEXPECTED" ]; then
    echo "⚠️  REQ-531: extension/ contains files not on the publish allowlist (will NOT ship to users):" >&2
    echo "$UNEXPECTED" | sed 's/^/    /' >&2
fi

# --- Pack via Chrome with an isolated profile ---
PROFILE_DIR="$(mktemp -d -t xrobin-ext-profile-XXXXXX)"
chmod 700 "$PROFILE_DIR"

# Capture Chrome's stderr; cat it on failure (drag-install
# debugging in the future will appreciate not chasing /dev/null).
CHROME_STDERR="$(mktemp -t xrobin-chrome-stderr-XXXXXX)"
if ! "$CHROME_BIN" \
        --pack-extension="$STAGE_DIR" \
        --pack-extension-key="$KEY_TMP" \
        --user-data-dir="$PROFILE_DIR" \
        --no-first-run \
        --no-default-browser-check \
        >/dev/null 2>"$CHROME_STDERR"; then
    echo "❌ REQ-531: Chrome --pack-extension failed:" >&2
    cat "$CHROME_STDERR" >&2
    rm -f "$CHROME_STDERR"
    exit 1
fi
rm -f "$CHROME_STDERR"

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
# Pass path via env to avoid shell interpolation.
CRX_VERSION=$(REQ531_CRX_PATH="$PACKED_CRX" python3 -c "
import os, struct
with open(os.environ['REQ531_CRX_PATH'], 'rb') as f:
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
# Use $SHASUM_CMD set during dep check (was hardcoded
# `shasum -a 256` which fails on Linux without macOS-style wrapper).
CRX_SHA=$($SHASUM_CMD "$CRX" | awk '{print $1}')
echo "CRX: $CRX (${CRX_SHA})" >&2

# Cleanup key + stage + profile early. The trap is belt-and-suspenders.
rm -rf "$KEY_DIR" "$STAGE_DIR" "$PROFILE_DIR"
KEY_DIR=""; STAGE_DIR=""; PROFILE_DIR=""

# --- Upload: CRX first (immutable), then updates.xml (cache-control: 5min) ---
CRX_URL="https://storage.googleapis.com/${BUCKET}/testrobin-${LOCAL_VER}.crx"

echo "Uploading CRX → ${CRX_URL}" >&2
gsutil -h "Cache-Control:public,max-age=31536000,immutable" \
    cp "$CRX" "gs://${BUCKET}/testrobin-${LOCAL_VER}.crx" >&2

# Pass values via env into a single-quoted heredoc
# so the XML body is literal (matches the Python heredoc hardening pattern).
REQ531_APP_ID="$APP_ID" REQ531_CRX_URL="$CRX_URL" REQ531_LOCAL_VER="$LOCAL_VER" \
    python3 - > "$DIST_DIR/updates.xml" << 'PYEOF'
import os
print(f"""<?xml version='1.0' encoding='UTF-8'?>
<gupdate xmlns='http://www.google.com/update2/response' protocol='2.0'>
  <app appid='{os.environ["REQ531_APP_ID"]}'>
    <updatecheck codebase='{os.environ["REQ531_CRX_URL"]}' version='{os.environ["REQ531_LOCAL_VER"]}' />
  </app>
</gupdate>""")
PYEOF

echo "Uploading updates.xml" >&2
# `max-age=300, no-cache` is semantically muddled
# (no-cache forces revalidation every fetch, undermining max-age=300).
# Use `max-age=300, must-revalidate` — caches updates.xml for 5min, then
# revalidates against the origin, matching the documented 5min behaviour.
gsutil -h "Cache-Control:max-age=300, must-revalidate" \
    cp "$DIST_DIR/updates.xml" "gs://${BUCKET}/updates.xml" >&2

echo "" >&2
echo "✓ Published testrobin v${LOCAL_VER}" >&2
echo "  CRX URL:  ${CRX_URL}" >&2
echo "  XML URL:  https://storage.googleapis.com/${BUCKET}/updates.xml" >&2
echo "  CRX hash: ${CRX_SHA}" >&2
