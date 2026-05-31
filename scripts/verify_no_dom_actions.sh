#!/usr/bin/env bash
# verify_no_dom_actions.sh — REQ-476 + REQ-528 + REQ-529 enforcement.
#
# REQ-476 (2026-05-26 / 2026-05-28): no DOM-based element-
# targeting code paths in extension/content.js. Per the vision-only
# architecture, content.js is restricted to ping/pong, lifecycle acks,
# take_screenshot, scroll_viewport, hitl_confirm, and the REQ-052
# marker overlay. ALL action execution lives in background.js via CDP.
#
# REQ-528 + REQ-529 (2026-05-31): no DOM read-back / state-query paths
# anywhere — content.js, background.js, or backend. The rule:
# DOM is not available by
# default, not in general. Removed symbols are blocked from
# resurrection across the relevant trees.
#
# Exit 0 = clean
# Exit 1 = dead-code resurrection detected
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CONTENT_JS="$REPO_ROOT/extension/content.js"
BACKGROUND_JS="$REPO_ROOT/extension/background.js"
BACKEND_DIR="$REPO_ROOT/backend"

if [ ! -f "$CONTENT_JS" ]; then
  echo "FAIL: $CONTENT_JS not found" >&2
  exit 1
fi

# REQ-476 forbidden symbols (content.js dead-code resurrection).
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

# REQ-528 + REQ-529 forbidden symbols (DOM read-back resurrection).
# Scanned across content.js, background.js, and backend/*.py.
REQ528_FORBIDDEN=(
  "get_focused_element"
  "query_focused_element"
  "_capture_dom"
  "_format_dom_context"
  "dom_context"
  "_dom_url"
)

found=0

# Helper: emit live (non-comment) matches for a symbol in a file.
# Drops:
#   - lines that begin with //, *, or /* (JS/Python comment shapes)
#   - Python comment-only lines starting with #
#   - lines where the symbol appears AFTER an inline // or # comment marker
_live_matches() {
  local symbol="$1" file="$2" matches live live_no_inline
  matches=$(grep -n -F "$symbol" "$file" 2>/dev/null || true)
  [ -z "$matches" ] && return 0
  # Drop comment-only lines (JS and Python)
  live=$(echo "$matches" | grep -v -E '^\s*[0-9]+:\s*(//|\*|/\*|#)' || true)
  [ -z "$live" ] && return 0
  # Drop inline-comment-after lines for JS and Python
  live_no_inline=$(echo "$live" | awk -v s="$symbol" '
    {
      # Strip the leading "lineno:" then split on // or # comment markers
      line = $0
      sub(/^[0-9]+:/, "", line)
      # JS-style inline comment
      idx_js = index(line, "//")
      idx_py = index(line, "#")
      code = line
      if (idx_js > 0) code = substr(line, 1, idx_js - 1)
      else if (idx_py > 0) code = substr(line, 1, idx_py - 1)
      if (index(code, s) > 0) print $0
    }' || true)
  if [ -n "$live_no_inline" ]; then
    echo "FAIL: forbidden symbol resurrected ($symbol) in $file:" >&2
    echo "$live_no_inline" >&2
    return 1
  fi
  return 0
}

# REQ-476 sweep — content.js only.
for symbol in "${FORBIDDEN_SYMBOLS[@]}"; do
  if ! _live_matches "$symbol" "$CONTENT_JS"; then
    found=1
  fi
done

# REQ-528 + REQ-529 sweep — content.js, background.js, and backend/*.py.
for symbol in "${REQ528_FORBIDDEN[@]}"; do
  if ! _live_matches "$symbol" "$CONTENT_JS"; then
    found=1
  fi
  if [ -f "$BACKGROUND_JS" ]; then
    if ! _live_matches "$symbol" "$BACKGROUND_JS"; then
      found=1
    fi
  fi
  if [ -d "$BACKEND_DIR" ]; then
    while IFS= read -r py_file; do
      if ! _live_matches "$symbol" "$py_file"; then
        found=1
      fi
    done < <(find "$BACKEND_DIR" -name '*.py' -not -path '*/tests/*' -not -path '*/__pycache__/*')
  fi
done

# read_dom / dom_state get a slightly different treatment because their
# names are short and might appear in unrelated context. Scope them to
# the WS-message-handler files only.
for symbol in "read_dom" "dom_state"; do
  if ! _live_matches "$symbol" "$CONTENT_JS"; then
    found=1
  fi
  if [ -f "$BACKGROUND_JS" ]; then
    if ! _live_matches "$symbol" "$BACKGROUND_JS"; then
      found=1
    fi
  fi
  if [ -f "$BACKEND_DIR/main.py" ]; then
    if ! _live_matches "$symbol" "$BACKEND_DIR/main.py"; then
      found=1
    fi
  fi
  if [ -f "$BACKEND_DIR/orchestrator.py" ]; then
    if ! _live_matches "$symbol" "$BACKEND_DIR/orchestrator.py"; then
      found=1
    fi
  fi
  if [ -f "$BACKEND_DIR/agent_orchestrator.py" ]; then
    if ! _live_matches "$symbol" "$BACKEND_DIR/agent_orchestrator.py"; then
      found=1
    fi
  fi
done

if [ "$found" -ne 0 ]; then
  echo "" >&2
  echo "REQ-528 / REQ-529 violation: vision-only architecture forbids DOM" >&2
  echo "read-back, state queries, and dead-code resurrection across" >&2
  echo "content.js, background.js, and backend/. See ARCHITECTURE.md" >&2
  echo "section 'Vision-Only Pipeline'." >&2
  exit 1
fi

echo "REQ-476 + REQ-528 + REQ-529 OK: no forbidden symbols across the scanned tree."
