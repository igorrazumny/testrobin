#!/usr/bin/env bash
# REQ-594 phase 2, step 3: the operator commands, in dry run (the operator plan,
# section 4). Runs deploy/aws/lifecycle/commands.py with the operator's own AWS credentials; make lifecycle-status,
# wake, hold HOURS=n and sleep [ARGS=--force] call it. In step 3 every write goes to intent#dry-run only.
set -euo pipefail
command -v aws >/dev/null || { echo "FATAL: aws is needed" >&2; exit 1; }
command -v python3 >/dev/null || { echo "FATAL: python3 is needed" >&2; exit 1; }
exec python3 -I "$(cd "$(dirname "$0")" && pwd)/lifecycle/commands.py" "$@"
