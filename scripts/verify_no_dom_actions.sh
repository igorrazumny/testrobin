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
# Filter lines that are entirely inside comments. Two patterns covered:
#   1. Line-start //, *, /* (single-line + block-comment continuation)
#   2. Inline // comment where the symbol appears AFTER the //
# Multi-line /* ... */ blocks where the open/close are on different lines
# aren't perfectly handled — false positive there is acceptable.
for symbol in "${FORBIDDEN_SYMBOLS[@]}"; do
  matches=$(grep -n -F "$symbol" "$CONTENT_JS" 2>/dev/null || true)
  if [ -z "$matches" ]; then continue; fi
  # Drop comment-only lines
  live=$(echo "$matches" | grep -v -E '^\s*[0-9]+:\s*(//|\*|/\*)' || true)
  if [ -z "$live" ]; then continue; fi
  # Drop lines where the symbol appears AFTER an inline // comment marker
  # (a line like `foo();  // not captureAndExecuteAt() — that's deleted`)
  live_no_inline=$(echo "$live" | awk -F'//' -v s="$symbol" '{
    code = $1
    if (index(code, s) > 0) print
  }' || true)
  if [ -z "$live_no_inline" ]; then continue; fi
  echo "FAIL: forbidden symbol resurrected: $symbol" >&2
  echo "$live_no_inline" >&2
  found=1
done

if [ "$found" -ne 0 ]; then
  echo "" >&2
  echo "REQ-476 violation: content.js MUST NOT contain DOM-based element-" >&2
  echo "targeting code. All action execution lives in background.js via CDP." >&2
  exit 1
fi

echo "REQ-476 OK: no dead-code symbols in $CONTENT_JS"
