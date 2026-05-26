#!/usr/bin/env bash
# test_extension_manifest.sh — REQ-061 + REQ-454 automated test (manifest contents)
#
# Verifies that extension/manifest.json carries the canonical fields:
#   1. "key" field is present and is valid base64       (REQ-061: stable ID via public key)
#   2. The decoded "key" is a 2048-bit RSA DER public key (REQ-061)
#   3. "name" field equals the plain canonical name      (REQ-454: leet tag removed)
#   4. The derived Chrome extension ID is the canonical one (REQ-061: ID derives from key)
#
# Exit 0 = all pass, exit 1 = any fail.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MANIFEST="$REPO_ROOT/extension/manifest.json"
CANONICAL_NAME='TestRobin'
CANONICAL_ID='ojakfopibileekajggookmepjikdijbo'

if [ ! -f "$MANIFEST" ]; then
  echo "FAIL: manifest not found at $MANIFEST" >&2
  exit 1
fi

fail=0
assert_eq() {
  local got="$1" want="$2" msg="$3"
  if [ "$got" = "$want" ]; then
    echo "  PASS: $msg"
  else
    echo "  FAIL: $msg — got '$got', want '$want'"
    fail=1
  fi
}

# --- Test 1: "key" field present
echo "Test 1: manifest has 'key' field"
key_present=$(python3 -c "
import json, sys
m = json.load(open(sys.argv[1]))
print('yes' if isinstance(m.get('key'), str) and m['key'] else 'no')
" "$MANIFEST")
assert_eq "$key_present" "yes" "'key' field present and non-empty"

# --- Test 2: "key" is valid base64 + decodes to RSA 2048 DER
echo "Test 2: 'key' is valid base64 DER (RSA 2048 public key)"
key_valid=$(python3 -c "
import json, base64, sys
m = json.load(open(sys.argv[1]))
key = m.get('key', '')
try:
    der = base64.b64decode(key, validate=True)
except Exception as e:
    print(f'invalid_base64: {e}')
    sys.exit(0)
# DER for an RSA 2048 SubjectPublicKeyInfo is around 270 bytes
if 250 <= len(der) <= 320:
    print('ok')
else:
    print(f'unexpected_der_length: {len(der)}')
" "$MANIFEST")
assert_eq "$key_valid" "ok" "key decodes to ~270 byte DER"

# --- Test 3: "name" is exactly the expected name
echo "Test 3: 'name' is the expected name"
name_val=$(python3 -c "
import json, sys
m = json.load(open(sys.argv[1]))
print(m.get('name', ''))
" "$MANIFEST")
assert_eq "$name_val" "$CANONICAL_NAME" "name field"

# --- Test 4: Derived Chrome extension ID matches canonical
echo "Test 4: derived Chrome ID matches canonical"
derived_id=$(python3 -c "
import json, base64, hashlib, sys
m = json.load(open(sys.argv[1]))
der = base64.b64decode(m['key'])
h = hashlib.sha256(der).hexdigest()[:32]
print(''.join(chr(ord('a') + int(c, 16)) for c in h))
" "$MANIFEST")
assert_eq "$derived_id" "$CANONICAL_ID" "Chrome extension ID"

# --- Summary
echo "----"
if [ "$fail" -eq 0 ]; then
  echo "All REQ-061 manifest tests passed."
  exit 0
else
  echo "FAILED: at least one REQ-061 manifest test failed."
  exit 1
fi
