#!/usr/bin/env bash
# verify_no_dom_actions.sh — REQ-476 enforcement: no DOM-based element-targeting
# code paths in extension/content.js.
#
# Per the 2026-05-26 audit and its 2026-05-28 validation, content.js
# is restricted to: ping/pong, lifecycle acks, take_screenshot, scroll_viewport,
# hitl_confirm, and the REQ-052 marker overlay. ALL action execution lives
# in background.js via CDP. The previous DOM-execution path was deleted as
# dead code; this script prevents resurrection.
#
# Exit 0 = clean (no forbidden symbols found)
# Exit 1 = dead-code resurrection detected
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CONTENT_JS="$REPO_ROOT/extension/content.js"

if [ ! -f "$CONTENT_JS" ]; then
  echo "FAIL: $CONTENT_JS not found" >&2
  exit 1
fi

# Forbidden symbols — these were the dead-code execution path deleted by REQ-476.
# If any reappear in content.js outside of comments, the build fails.
FORBIDDEN_SYMBOLS=(
  "captureAndExecuteAt"
  "captureAndExecute("
  "function executeAction"
  "function doNavigate"
  "function doWait"
  "function doVerify"
  "function doScroll"
  "function doClick"
  "function doType"
  "function doSelect"
  "function doClear"
  "function highlightElement"
  "function readPageState"
  "function setNativeValue"
  "function isVisible"
  "function getLabel"
  "function getBoundingInfo"
)

found=0
for symbol in "${FORBIDDEN_SYMBOLS[@]}"; do
  # Match the symbol but exclude single-line comments mentioning it.
  # Bash regex doesn't capture multi-line context, so we use grep -v on
  # commented lines after the initial match.
  if grep -n -F "$symbol" "$CONTENT_JS" 2>/dev/null \
      | grep -v -E '^\s*[0-9]+:\s*(//|\*|/\*)' \
      | grep -q "$symbol"; then
    echo "FAIL: forbidden symbol resurrected: $symbol" >&2
    grep -n -F "$symbol" "$CONTENT_JS" | grep -v -E '^\s*[0-9]+:\s*(//|\*|/\*)' >&2 || true
    found=1
  fi
done

if [ "$found" -ne 0 ]; then
  echo "" >&2
  echo "REQ-476 violation: content.js MUST NOT contain DOM-based element-" >&2
  echo "targeting code. All action execution lives in background.js via CDP." >&2
  exit 1
fi

echo "REQ-476 OK: no dead-code symbols in $CONTENT_JS"
