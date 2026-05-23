#!/usr/bin/env bash
# bump_extension_version.sh — REQ-060
#
# Increments the 4th component (BUILD) of an extension manifest's version
# field. Format: MAJOR.MINOR.PATCH.BUILD. BUILD overflows to PATCH+1 at 100.
#
# Usage:
#   bash scripts/bump_extension_version.sh
#       # bump extension/manifest.json (the default), print new version
#   bash scripts/bump_extension_version.sh --show
#       # print current version, do not modify
#   bash scripts/bump_extension_version.sh --manifest /path/to/manifest.json
#       # bump a specific manifest (used by the test suite)
#   bash scripts/bump_extension_version.sh --manifest /path --show
#       # combine: show that manifest's current version without modifying
#
# Why: after the user clicks ↻ Reload at chrome://extensions, the version
# number visibly changes — so we know unambiguously that Chrome swapped the
# service-worker code instead of serving a cached one. This is the diagnostic
# tool that catches the 2026-05-22 class of "code on disk but Chrome didn't
# load it" failures.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MANIFEST="$REPO_ROOT/extension/manifest.json"
SHOW=0

while [ $# -gt 0 ]; do
  case "$1" in
    --show)
      SHOW=1
      shift
      ;;
    --manifest)
      if [ -z "${2:-}" ]; then
        echo "ERROR: --manifest requires a path argument" >&2
        exit 1
      fi
      MANIFEST="$2"
      shift 2
      ;;
    -h|--help)
      sed -n 's/^# \?//p' "${BASH_SOURCE[0]}" | head -20
      exit 0
      ;;
    *)
      echo "ERROR: unknown argument: $1" >&2
      echo "Usage: bump_extension_version.sh [--show] [--manifest PATH]" >&2
      exit 1
      ;;
  esac
done

if [ ! -f "$MANIFEST" ]; then
  echo "ERROR: manifest not found at $MANIFEST" >&2
  exit 1
fi

if [ "$SHOW" = "1" ]; then
  python3 -c "import json,sys; print(json.load(open(sys.argv[1]))['version'])" "$MANIFEST"
  exit 0
fi

# Use python3 for safe JSON read/write (no regex on JSON).
python3 - "$MANIFEST" <<'PY'
import json, sys
path = sys.argv[1]
with open(path) as f:
    m = json.load(f)
parts = m['version'].split('.')
# Pad to 4 components if shorter.
while len(parts) < 4:
    parts.append('0')
try:
    parts = [int(p) for p in parts]
except ValueError:
    print(f"ERROR: non-integer version components in {m['version']}", file=sys.stderr)
    sys.exit(2)
major, minor, patch, build = parts[0], parts[1], parts[2], parts[3]
build += 1
if build >= 100:
    build = 0
    patch += 1
new_version = f"{major}.{minor}.{patch}.{build}"
m['version'] = new_version
with open(path, 'w') as f:
    json.dump(m, f, indent=2)
    f.write('\n')
print(new_version)
PY
