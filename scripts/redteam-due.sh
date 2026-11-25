#!/usr/bin/env bash
# Daily (03:30, launchd com.agent-infra.redteam-due): red-team every agent that is due (scripts/redteam_due.py).
set -uo pipefail
cd "$(cd "$(dirname "$0")/.." && pwd -P)"
exec uv run --frozen --no-dev python scripts/redteam_due.py "$@"
