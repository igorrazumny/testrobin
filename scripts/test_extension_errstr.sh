#!/usr/bin/env bash
# test_extension_errstr.sh — REQ-432 unit test for errStr() helper
# in extension/background.js. errStr is pure JS, so it
# IS unit-testable without real Chrome — the Test-Skip blanket only covered
# SPA-transition / runReady race behaviour, not pure utilities.
#
# Exit 0 = all pass, exit 1 = any fail.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BG_JS="$REPO_ROOT/extension/background.js"

if [ ! -f "$BG_JS" ]; then
  echo "FAIL: $BG_JS not found" >&2
  exit 1
fi

# Extract the errStr function definition from background.js so we test the
# REAL implementation, not a copy. Awk grabs from "function errStr" to the
# matching closing brace via a tiny brace counter.
ERRSTR_SRC=$(awk '
  /^function errStr\(/ { capture = 1 }
  capture {
    print
    for (i = 1; i <= length($0); i++) {
      c = substr($0, i, 1)
      if (c == "{") depth++
      else if (c == "}") {
        depth--
        if (depth == 0 && capture) { capture = 0; exit }
      }
    }
  }
' "$BG_JS")

if [ -z "$ERRSTR_SRC" ]; then
  echo "FAIL: errStr() not found in $BG_JS" >&2
  exit 1
fi

# Run the extracted source + assertions through node.
node - <<NODE
${ERRSTR_SRC}

let failed = 0;
function assert(name, got, want) {
  if (got === want) {
    console.log("  PASS:", name);
  } else {
    console.log("  FAIL:", name, "— got", JSON.stringify(got), "want", JSON.stringify(want));
    failed++;
  }
}

assert("Error with message", errStr(new Error("boom")), "boom");
assert("Error with empty message", errStr(new Error("")), "Error");
assert("plain string", errStr("oops"), "oops");
assert("plain number", errStr(42), "42");
assert("null", errStr(null), "unknown");
assert("undefined", errStr(undefined), "unknown");
assert("plain object", errStr({code: 5, msg: "x"}), '{"code":5,"msg":"x"}');
assert("empty object", errStr({}), "{}");
assert("boolean", errStr(false), "false");

// Circular object falls back to String() without throwing.
const circular = {};
circular.self = circular;
const circularResult = errStr(circular);
if (typeof circularResult === "string" && circularResult.length > 0) {
  console.log("  PASS: circular object → non-empty string (", circularResult, ")");
} else {
  console.log("  FAIL: circular object should not throw, got:", circularResult);
  failed++;
}

if (failed > 0) {
  console.log("");
  console.log(failed, "test(s) failed.");
  process.exit(1);
}
console.log("");
console.log("All errStr() tests passed.");
NODE
