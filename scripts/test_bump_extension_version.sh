#!/usr/bin/env bash
# test_bump_extension_version.sh — REQ-060 automated test
#
# Verifies the bumper's contract on a throwaway temp manifest:
#   1. BUILD increments on each invocation (idempotency = repeat-safe, never no-op)
#   2. 99 -> overflow: BUILD resets to 0, PATCH +1
#   3. 3-component starting version is padded to 4 components
#   4. --show prints version without modifying file
#
# Exit 0 = all pass, exit 1 = any fail.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BUMPER="$REPO_ROOT/scripts/bump_extension_version.sh"
TMPDIR_OUT="$(mktemp -d)"
trap 'rm -rf "$TMPDIR_OUT"' EXIT

# Shim: create a throwaway "extension/manifest.json" the bumper can find.
mkdir -p "$TMPDIR_OUT/extension"
TMP_MANIFEST="$TMPDIR_OUT/extension/manifest.json"

# Override REPO_ROOT inside the bumper by symlinking scripts/ into the temp tree
# and running the bumper from there — the bumper resolves $REPO_ROOT relative to
# its own location.
mkdir -p "$TMPDIR_OUT/scripts"
ln -sf "$BUMPER" "$TMPDIR_OUT/scripts/bump_extension_version.sh"
TMP_BUMPER="$TMPDIR_OUT/scripts/bump_extension_version.sh"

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
v1=$(bash "$TMP_BUMPER")
v2=$(bash "$TMP_BUMPER")
v3=$(bash "$TMP_BUMPER")
assert_eq "$v1" "0.1.0.2" "first bump"
assert_eq "$v2" "0.1.0.3" "second bump (idempotent: did not no-op)"
assert_eq "$v3" "0.1.0.4" "third bump"

# --- Test 2: 99 -> overflow rolls BUILD to 0, PATCH +1
echo "Test 2: BUILD overflow at 99 -> PATCH +1"
printf '%s\n' '{"manifest_version":3,"name":"X","version":"0.1.0.99"}' > "$TMP_MANIFEST"
v_overflow=$(bash "$TMP_BUMPER")
assert_eq "$v_overflow" "0.1.1.0" "0.1.0.99 + 1 = 0.1.1.0"

# Verify next bump after overflow is 0.1.1.1
v_after=$(bash "$TMP_BUMPER")
assert_eq "$v_after" "0.1.1.1" "0.1.1.0 + 1 = 0.1.1.1"

# --- Test 3: 3-component starting version padded to 4
echo "Test 3: 3-component version padded"
printf '%s\n' '{"manifest_version":3,"name":"X","version":"0.1.0"}' > "$TMP_MANIFEST"
v_pad=$(bash "$TMP_BUMPER")
assert_eq "$v_pad" "0.1.0.1" "0.1.0 (3 parts) padded then bumped to 0.1.0.1"

# --- Test 4: --show prints version without modifying
echo "Test 4: --show is read-only"
printf '%s\n' '{"manifest_version":3,"name":"X","version":"0.5.0.7"}' > "$TMP_MANIFEST"
v_show=$(bash "$TMP_BUMPER" --show)
assert_eq "$v_show" "0.5.0.7" "--show returns current"
v_unchanged=$(python3 -c "import json,sys; print(json.load(open(sys.argv[1]))['version'])" "$TMP_MANIFEST")
assert_eq "$v_unchanged" "0.5.0.7" "--show did not modify file"

# --- Summary
echo "----"
if [ "$fail" -eq 0 ]; then
  echo "All REQ-060 bump tests passed."
  exit 0
else
  echo "FAILED: at least one REQ-060 bump test failed."
  exit 1
fi
