#!/usr/bin/env bash
# Selftest task round trip (TASK-133): post/claim/complete a task as the selftest agent; needs no worker. PASS/FAIL.
#   HUB_TOKEN_ADMIN=<selftest token> scripts/selftest-task.sh   (selftest.sh passes its own token)
set -euo pipefail
cd "$(dirname "$0")/.."
[ -n "${HUB_TOKEN_ADMIN:-}" ] || { echo "set HUB_TOKEN_ADMIN (the selftest token)" >&2; exit 2; }
exec uv run --frozen --no-dev python scripts/selftest_task.py "$@"
