#!/usr/bin/env bash
# package-extension-zip.sh — produce a sideload-ready ZIP for email delivery.
#
# Output: dist/testrobin-<version>.zip
#   Unzips to a single flat folder containing manifest.json + assets + INSTALL.md
#   so the tester points "Load Unpacked" at the unzipped folder directly (no
#   one-level-deeper-into-extension/ trap).
#
# Why ZIP not .crx: Chrome has blocked installation of sideloaded .crx files
# since Chrome 76. The only paths that actually work for non-WebStore
# distribution are enterprise force-install or unpacked Load-Unpacked. For
# Demo-style delivery, unpacked + Load Unpacked is the path of least
# friction (tester toggles Developer Mode once, then Load Unpacked the folder).
#
# Hardening:
#   - explicit dependency check (zip, python3, mktemp)
#   - explicit file allowlist (no copy-all + post-prune dance — avoids
#     accidentally shipping .env / .git / *.pem)
#   - cross-platform safe directory copy (cp -R src/. dst/ — sidesteps the
#     GNU vs BSD trailing-slash semantics quirk)
#   - python3 json.load for manifest version parsing (was grep+sed; brittle
#     if the manifest is ever reformatted)
#
# Usage:
#   bash scripts/package-extension-zip.sh

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
EXT_DIR="$REPO_ROOT/extension"
DIST_DIR="$REPO_ROOT/dist"
INSTALL_MD="$REPO_ROOT/docs/extension/INSTALL.md"

# --- Dependency check ---
for dep in zip python3 mktemp; do
  if ! command -v "$dep" >/dev/null 2>&1; then
    echo "FAIL: required dependency '$dep' not found on PATH" >&2
    exit 1
  fi
done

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

# --- Read version from manifest (python3 json.load — survives whitespace and
# field-order changes that would break grep+sed).
# Quoted heredoc (<<'PY') instead of -c with a single-quoted
# string body. Single quotes inside single quotes cannot be escaped in bash,
# so the previous form `'version'` actually closed/reopened the shell string
# mid-script. It worked by coincidence of bash adjacent-string concatenation;
# the next maintainer to touch the inner Python would have stepped on the
# trap. The quoted heredoc passes the Python script verbatim — no shell
# interpolation of $sys.argv or the single quotes around 'version'. ---
VERSION="$(python3 - "$EXT_DIR/manifest.json" <<'PY'
import json, sys
# Explicit utf-8 so a Windows host (default encoding
# cp1252) parses manifest.json reliably if it ever gains UTF-8 bytes
# (description copy, name etc.).
with open(sys.argv[1], encoding="utf-8") as f:
    m = json.load(f)
v = m.get("version")
if not v or not isinstance(v, str):
    sys.exit("manifest.json missing string 'version' field")
print(v)
PY
)"

if [ -z "$VERSION" ]; then
  echo "FAIL: could not parse version from manifest.json" >&2
  exit 1
fi

OUT_NAME="testrobin-$VERSION"
OUT_ZIP="$DIST_DIR/$OUT_NAME.zip"

mkdir -p "$DIST_DIR"
rm -f "$OUT_ZIP"

# --- Stage with EXPLICIT allowlist ---
# Layout the tester sees after unzip:
#   $OUT_NAME/
#     manifest.json           ← Load Unpacked points here
#     background.js
#     content.js
#     popup.html
#     icons/
#     INSTALL.md
#
# Allowlist exists so a stray dev artifact (.env, .git/, *.pem, *.log,
# node_modules/, .DS_Store) can never leak into the tester's hands.
# Anything NOT enumerated here is silently dropped, which is the safe default
# for a customer-facing delivery artifact.
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT
mkdir -p "$STAGE/$OUT_NAME"

# Files at the extension root.
# REQ-514: hard-fail if any REQUIRED runtime asset is
# missing — silently skipping background.js or content.js would produce a
# 'successful' ZIP that Chrome refuses to install. Optional assets (popup.*)
# may legitimately be absent for non-popup builds; their absence is fine.
# popup.html is declared in manifest.json as
# default_popup; shipping the extension without it would make Chrome
# fail when the user clicks the toolbar icon. popup.js is loaded by
# popup.html so it is transitively required too.
# (Comments live OUTSIDE the array literal — bash array parens still
# track quote state through # so apostrophes in 'it is' inside the
# array would unbalance the parser.)
EXT_REQUIRED=(
  "manifest.json"
  "background.js"
  "content.js"
  "popup.html"
  "popup.js"
)
for f in "${EXT_REQUIRED[@]}"; do
  src="$EXT_DIR/$f"
  if [ ! -f "$src" ]; then
    echo "FAIL: required extension asset missing: $src" >&2
    echo "      Refusing to produce a broken ZIP that Chrome would reject at install." >&2
    exit 1
  fi
  cp "$src" "$STAGE/$OUT_NAME/"
done
# EXT_OPTIONAL removed; popup.html and popup.js are
# both required since the manifest declares default_popup. If a future
# build legitimately needs optional assets, re-introduce the loop with
# a guard so set -u does not trip on an empty array expansion.

# Directories at the extension root — copy CONTENTS via the src/. form so
# the behavior is identical on GNU and BSD cp (no trailing-slash quirk).
EXT_DIR_ALLOWLIST=(
  "icons"
)
for d in "${EXT_DIR_ALLOWLIST[@]}"; do
  src="$EXT_DIR/$d"
  if [ -d "$src" ]; then
    mkdir -p "$STAGE/$OUT_NAME/$d"
    cp -R "$src/." "$STAGE/$OUT_NAME/$d/"
  fi
done

# Strip macOS noise that hides inside the copied subdirs.
find "$STAGE/$OUT_NAME" -name ".DS_Store" -delete

# Tester-facing install guide sits alongside the manifest, not nested.
cp "$INSTALL_MD" "$STAGE/$OUT_NAME/INSTALL.md"

(cd "$STAGE" && zip -rq "$OUT_ZIP" "$OUT_NAME")

SIZE_KB=$(( $(wc -c < "$OUT_ZIP") / 1024 ))
echo "OK: $OUT_ZIP ($SIZE_KB KB)"
echo ""
echo "Tester workflow:"
echo "  1. Unzip → produces folder '$OUT_NAME/'"
echo "  2. chrome://extensions → toggle Developer Mode"
echo "  3. Load Unpacked → select the unzipped '$OUT_NAME/' folder directly"
echo "     (manifest.json sits at the root — no extension/ subfolder this time)"
echo ""
echo "Full instructions inside the ZIP as INSTALL.md."
