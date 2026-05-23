#!/usr/bin/env bash
# test_bump_extension_version.sh — REQ-060 automated test
#
# Verifies the bumper's contract on a throwaway temp manifest. Uses the
# bumper's --manifest flag for clean isolation — no symlinks, no BASH_SOURCE
# trickery, and no possibility of mutating the real extension/manifest.json.
#
#   1. BUILD increments on each invocation (idempotency = repeat-safe, never no-op)
#   2. 99 -> overflow: BUILD resets to 0, PATCH +1
#   3. 3-component starting version is padded to 4 components
#   4. --show prints version without modifying file
#   5. Unknown args produce an error
#
# Exit 0 = all pass, exit 1 = any fail.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BUMPER="$REPO_ROOT/scripts/bump_extension_version.sh"
REAL_MANIFEST="$REPO_ROOT/extension/manifest.json"

TMPDIR_OUT="$(mktemp -d)"
trap 'rm -rf "$TMPDIR_OUT"' EXIT
TMP_MANIFEST="$TMPDIR_OUT/manifest.json"

# Snapshot the real manifest so we can assert at the end that the test
# did not accidentally mutate it.
REAL_BEFORE=""
if [ -f "$REAL_MANIFEST" ]; then
  REAL_BEFORE="$(python3 -c "import json,sys; print(json.load(open(sys.argv[1]))['version'])" "$REAL_MANIFEST")"
fi

fail=0
assert_eq() {
  local got="$1" want="$2" msg="$3"
  if [ "$got" = "$want" ]; then
    echo "  PASS: $msg ($got)"
  else
    echo "  FAIL: $msg — got '$got', want '$want'"
    fail=1
  fi
}

# --- Test 1: idempotency — each call increments BUILD
echo "Test 1: BUILD increments on each call"
printf '%s\n' '{"manifest_version":3,"name":"X","version":"0.1.0.1"}' > "$TMP_MANIFEST"
v1=$(bash "$BUMPER" --manifest "$TMP_MANIFEST")
v2=$(bash "$BUMPER" --manifest "$TMP_MANIFEST")
v3=$(bash "$BUMPER" --manifest "$TMP_MANIFEST")
assert_eq "$v1" "0.1.0.2" "first bump"
assert_eq "$v2" "0.1.0.3" "second bump (idempotent: did not no-op)"
assert_eq "$v3" "0.1.0.4" "third bump"

# --- Test 2: 99 -> overflow rolls BUILD to 0, PATCH +1
echo "Test 2: BUILD overflow at 99 -> PATCH +1"
printf '%s\n' '{"manifest_version":3,"name":"X","version":"0.1.0.99"}' > "$TMP_MANIFEST"
v_overflow=$(bash "$BUMPER" --manifest "$TMP_MANIFEST")
assert_eq "$v_overflow" "0.1.1.0" "0.1.0.99 + 1 = 0.1.1.0"
v_after=$(bash "$BUMPER" --manifest "$TMP_MANIFEST")
assert_eq "$v_after" "0.1.1.1" "0.1.1.0 + 1 = 0.1.1.1"

# --- Test 3: 3-component starting version padded to 4
echo "Test 3: 3-component version padded"
printf '%s\n' '{"manifest_version":3,"name":"X","version":"0.1.0"}' > "$TMP_MANIFEST"
v_pad=$(bash "$BUMPER" --manifest "$TMP_MANIFEST")
assert_eq "$v_pad" "0.1.0.1" "0.1.0 (3 parts) padded then bumped to 0.1.0.1"

# --- Test 4: --show is read-only
echo "Test 4: --show is read-only"
printf '%s\n' '{"manifest_version":3,"name":"X","version":"0.5.0.7"}' > "$TMP_MANIFEST"
v_show=$(bash "$BUMPER" --manifest "$TMP_MANIFEST" --show)
assert_eq "$v_show" "0.5.0.7" "--show returns current"
v_unchanged=$(python3 -c "import json,sys; print(json.load(open(sys.argv[1]))['version'])" "$TMP_MANIFEST")
assert_eq "$v_unchanged" "0.5.0.7" "--show did not modify file"

# --- Test 5: unknown argument errors
echo "Test 5: unknown arg is rejected"
if bash "$BUMPER" --bogus 2>/dev/null; then
  echo "  FAIL: --bogus should have exited non-zero"
  fail=1
else
  echo "  PASS: --bogus exited non-zero as expected"
fi

# --- Final isolation check: real manifest must be unchanged
echo "Test 6: real extension/manifest.json was not mutated"
if [ -n "$REAL_BEFORE" ]; then
  REAL_AFTER="$(python3 -c "import json,sys; print(json.load(open(sys.argv[1]))['version'])" "$REAL_MANIFEST")"
  assert_eq "$REAL_AFTER" "$REAL_BEFORE" "real manifest version unchanged"
else
  echo "  SKIP: no real manifest at $REAL_MANIFEST (CI shim?)"
fi

# --- Summary
echo "----"
if [ "$fail" -eq 0 ]; then
  echo "All REQ-060 bump tests passed."
  exit 0
else
  echo "FAILED: at least one REQ-060 bump test failed."
  exit 1
fi
