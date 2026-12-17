#!/usr/bin/env bash
# SELFTEST-EXERCISE: the weekly DM round trip (Monday 10:30, a LaunchAgent: integrations/launchd/install-weekly.sh). See selftest_weekly.py:
# a content-free probe (no reply asked) to each LIVE agent that has no round trip in the last 5 days; waits up to 10 min for the hub to see it
# READ (read cursor, displayed, ack) or answered, and writes the evidence file. Exit 0 = all read or answered (or nobody to probe), 1 = unread or failed sends, 2 = not set up.
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd -P)"
SECURITY="${SECURITY:-security}"
TOKEN="${HUB_TOKEN_SELFTEST:-}"
[ -n "$TOKEN" ] || TOKEN="$("$SECURITY" find-generic-password -a selftest -s agent-hub-selftest -w 2>/dev/null || true)"
[ -n "$TOKEN" ] || { echo "weekly-probe: not set up: no HUB_TOKEN_SELFTEST and no Keychain item agent-hub-selftest" >&2; exit 2; }
export HUB_TOKEN_SELFTEST="$TOKEN"
exec "${PYTHON3:-python3}" "$HERE/selftest_weekly.py" probe "$@"
