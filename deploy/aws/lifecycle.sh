#!/usr/bin/env bash
# REQ-594: the operator commands (the operator plan, section 4). Runs
# deploy/aws/lifecycle/commands.py with the operator's own AWS credentials; make lifecycle-status, wake, hold HOURS=n
# and sleep [ARGS=--force] call it. With no owner active (step 3) every write goes to intent#dry-run. With an active
# owner (step 6, part 4 (d); the wake commands' contract, section 5) make sleep and make wake write intent#live, nudge
# the owner and watch what became of their intent; hold and a forced sleep are refused; status names make owner.
set -euo pipefail
command -v aws >/dev/null || { echo "FATAL: aws is needed" >&2; exit 1; }
command -v python3 >/dev/null || { echo "FATAL: python3 is needed" >&2; exit 1; }
exec python3 -I "$(cd "$(dirname "$0")" && pwd)/lifecycle/commands.py" "$@"
