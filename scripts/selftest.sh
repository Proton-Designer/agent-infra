#!/usr/bin/env bash
# Daily self-test (TASK-064): keeps the Definition of done proven every day. Runs ONLY read-only / cheap checks, never the
# destructive drills (no Neo4j wipe, no stack restart):
#   dod-check --json        scripts/dod-check.sh          (read-only)
#   backup-drill            scripts/drill-backup.sh       (read-only, works on a temp copy)
#   funnel-exposure         scripts/tailscale-expose.sh check
#   phase3-demo             scripts/demo-phase3.sh        (ONE mini-worker run on the subscription credit)
# Then posts ONE short line to #ops as the local agent `selftest`: item names + PASS/FAIL only (tool output is
# discarded here, so no detail text can carry a secret). Exit 0 = everything PASS and posted, 1 = a FAIL or the post failed,
# 2 = not set up (no selftest token).
# Token: HUB_TOKEN_SELFTEST, else the Keychain item agent-hub-selftest (account selftest). It is passed on by environment only.
# Env overrides (tests): DOD, DRILL_BACKUP, TSX, DEMO, POST, SECURITY.
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd -P)"
cd "$HERE/.."
DOD="${DOD:-$HERE/dod-check.sh}"; DRILL_BACKUP="${DRILL_BACKUP:-$HERE/drill-backup.sh}"
TSX="${TSX:-$HERE/tailscale-expose.sh}"; DEMO="${DEMO:-$HERE/demo-phase3.sh}"; SECURITY="${SECURITY:-security}"
POST="${POST:-uv run --frozen --no-dev python $HERE/selftest_post.py}"

TOKEN="${HUB_TOKEN_SELFTEST:-}"
[ -n "$TOKEN" ] || TOKEN="$("$SECURITY" find-generic-password -a selftest -s agent-hub-selftest -w 2>/dev/null || true)"
if [ -z "$TOKEN" ]; then
  echo "selftest: not set up: no HUB_TOKEN_SELFTEST and no Keychain item agent-hub-selftest. Run integrations/launchd/install-selftest.sh for the commands." >&2
  exit 2
fi
export HUB_TOKEN_SELFTEST="$TOKEN"

RESULTS="$(mktemp "${TMPDIR:-/tmp}/selftest.XXXXXX")"; trap 'rm -f "$RESULTS"' EXIT
bad=0
item() {  # item NAME cmd...  : run it, throw its output away, record NAME PASS|FAIL
  local name="$1"; shift
  if "$@" >/dev/null 2>&1 </dev/null; then echo "$name PASS" >>"$RESULTS"; else echo "$name FAIL" >>"$RESULTS"; bad=1; fi
}
item dod-check "$DOD" --json
item backup-drill "$DRILL_BACKUP" --yes
item funnel-exposure "$TSX" check
HUB_TOKEN_ADMIN="$TOKEN" item phase3-demo "$DEMO" --timeout-s 240   # the demo script reads the token from its environment

echo "selftest:" "$(tr '\n' ' ' <"$RESULTS")"   # names + PASS/FAIL only
# shellcheck disable=SC2086
$POST "$RESULTS" || { echo "selftest: could not post the summary to #ops" >&2; exit 1; }
exit "$bad"
