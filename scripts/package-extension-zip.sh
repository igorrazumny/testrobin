#!/usr/bin/env bash
# package-extension-zip.sh — produce a sideload-ready ZIP for email delivery.
#
# Output: dist/testrobin-<version>.zip — contains the extension/
#   folder + INSTALL.md, ready for the tester to unzip and Load Unpacked.
#
# Why ZIP not .crx: Chrome has blocked installation of sideloaded .crx files
# since Chrome 76 (mid-2019). The tester downloads the .crx, then Chrome
# refuses with no override. Only enterprise force-install, Chrome Web Store,
# or unpacked Load-Unpacked actually work for non-WebStore distribution. For
# Demo-style delivery, unpacked + Load Unpacked is the path of least
# friction (tester toggles Developer Mode once, then Load Unpacked the folder).
#
# Usage:
#   bash scripts/package-extension-zip.sh
#
# The script reads the version from extension/manifest.json so the output
# filename always matches the in-extension version (no drift).

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
EXT_DIR="$REPO_ROOT/extension"
DIST_DIR="$REPO_ROOT/dist"
INSTALL_MD="$REPO_ROOT/docs/extension/INSTALL.md"

if [ ! -d "$EXT_DIR" ]; then
  echo "FAIL: $EXT_DIR not found" >&2
  exit 1
fi
if [ ! -f "$EXT_DIR/manifest.json" ]; then
  echo "FAIL: $EXT_DIR/manifest.json not found" >&2
  exit 1
fi
if [ ! -f "$INSTALL_MD" ]; then
  echo "FAIL: $INSTALL_MD not found — INSTALL guide must ship with the ZIP" >&2
  exit 1
fi

# Pull version straight from manifest.json so the filename can't drift from
# what the tester sees in chrome://extensions.  Plain grep+sed; no jq dep.
VERSION="$(grep -E '"version"\s*:' "$EXT_DIR/manifest.json" \
  | head -1 \
  | sed -E 's/.*"version"[[:space:]]*:[[:space:]]*"([^"]+)".*/\1/')"

if [ -z "$VERSION" ]; then
  echo "FAIL: could not parse version from manifest.json" >&2
  exit 1
fi

OUT_NAME="testrobin-$VERSION"
OUT_ZIP="$DIST_DIR/$OUT_NAME.zip"

mkdir -p "$DIST_DIR"
rm -f "$OUT_ZIP"

# Stage the contents in a temp dir so the tester's unzip produces a single
# top-level folder ($OUT_NAME/) instead of dumping files into their cwd.
# This is the smallest UX safeguard against the "where did my files go"
# unzip mistake.
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT
mkdir -p "$STAGE/$OUT_NAME"
cp -R "$EXT_DIR/" "$STAGE/$OUT_NAME/extension/"
cp "$INSTALL_MD" "$STAGE/$OUT_NAME/INSTALL.md"

# Strip macOS noise that would otherwise ship to the tester.
find "$STAGE/$OUT_NAME" -name ".DS_Store" -delete

(cd "$STAGE" && zip -rq "$OUT_ZIP" "$OUT_NAME")

SIZE_KB=$(( $(wc -c < "$OUT_ZIP") / 1024 ))
echo "OK: $OUT_ZIP ($SIZE_KB KB)"
echo ""
echo "Email this file to the tester. They unzip → open chrome://extensions →"
echo "toggle Developer Mode → Load Unpacked → select the 'extension' subfolder."
echo "Full instructions inside the ZIP as INSTALL.md."
