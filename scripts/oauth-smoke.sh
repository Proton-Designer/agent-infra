#!/usr/bin/env bash
# Public OAuth smoke test, run ON THE MINI: proves discovery -> client -> authorize -> approve (private dashboard, as ayman)
# -> token -> public /mcp (tools/list, whoami, one DM) -> revoke. See scripts/oauth_smoke.py for the details.
#   HUB_TOKEN_ADMIN=<owner token> scripts/oauth-smoke.sh [--base https://mini.tail497910.ts.net] [--keep] [--client-id URL]
# The owner token comes from the environment only (never argv); nothing secret is printed. Exit 0 pass, 1 a check failed, 2 setup.
set -euo pipefail
cd "$(dirname "$0")/.."
export PYTHONPATH="$PWD${PYTHONPATH:+:$PYTHONPATH}"  # `import hub` from scripts/*.py (uv run does not put the repo on sys.path)
[ -n "${HUB_TOKEN_ADMIN:-}" ] || { echo "set HUB_TOKEN_ADMIN to the owner (ayman) token" >&2; exit 2; }
exec uv run python scripts/oauth_smoke.py "$@"
