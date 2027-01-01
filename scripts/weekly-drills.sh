#!/usr/bin/env bash
# SELFTEST-EXERCISE: the two drills dod-check wants fresh every 7 days, run weekly (Sunday 04:00) from a LaunchAgent
# (integrations/launchd/install-weekly.sh). Each writes the evidence dod-check already reads.
#   1. drill-neo4j.sh --yes   graph wipe + rebuild from Drive. Never touches a team (the brain is read-degraded while it rebuilds).
#   2. drill-restart.sh --yes (MONTHLY, first Sunday) simulated reboot: boots out EVERY com.agent-infra service (hub, team-supervisor, hub-node, tailscaled...)
#                             and kills each daemon once. It would interrupt a working team, so it runs ONLY when `selftest_weekly.py
#                             busy` says quiet (no member busy/compacting, no agent busy, no task being worked in the last minutes);
#                             otherwise it is skipped, said in the log, and dod-check shows the drill ageing until a quiet night.
#                             Skip once: <data>/run/restart-drill.skip holding today's date (YYYY-MM-DD) skips it that day only.
#   Never `launchctl kickstart -k` anything here.
#   3. team_wake_e2e.py (TEAM-WAKE-FROM-START): a throwaway 2-member team must read its first DM with nobody typing (two real
#                             Claude sessions for about two minutes).
# Then ONE line to #ops as the local agent `selftest` (item names + PASS/FAIL only, nothing else), like the daily self-test.
# Exit 0 = nothing FAILed (a skip is not a FAIL), 1 = a drill FAILed or the post failed, 2 = not set up (no selftest token).
# Env overrides (tests): DRILL_DAY (day of month), NEO4J_DRILL, RESTART_DRILL, WAKE_DRILL, BUSY, POST, SECURITY, CAFFEINATE, AGENT_INFRA_DATA.
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd -P)"
cd "$HERE/.."
NEO4J_DRILL="${NEO4J_DRILL:-$HERE/drill-neo4j.sh}"; RESTART_DRILL="${RESTART_DRILL:-$HERE/drill-restart.sh}"
BUSY="${BUSY:-python3 $HERE/selftest_weekly.py busy}"; SECURITY="${SECURITY:-security}"; POST="${POST:-}"
TOKEN="${HUB_TOKEN_SELFTEST:-}"
[ -n "$TOKEN" ] || TOKEN="$("$SECURITY" find-generic-password -a selftest -s agent-hub-selftest -w 2>/dev/null || true)"
[ -n "$TOKEN" ] || { echo "weekly-drills: not set up: no HUB_TOKEN_SELFTEST and no Keychain item agent-hub-selftest" >&2; exit 2; }
export HUB_TOKEN_SELFTEST="$TOKEN"
export DRILL_SELF_LABEL="com.agent-infra.weekly-drills com.agent-infra.weekly-probe com.agent-infra.selftest"  # drill-restart must not boot out the job that is running it
CAFFEINATE="${CAFFEINATE-/usr/bin/caffeinate}"
if [ -n "$CAFFEINATE" ] && [ -x "$CAFFEINATE" ]; then "$CAFFEINATE" -i -s -w $$ >/dev/null 2>&1 </dev/null & fi
RESULTS="$(mktemp "${TMPDIR:-/tmp}/weekly-drills.XXXXXX")"; trap 'rm -f "$RESULTS"' EXIT
bad=0
run() {  # run NAME cmd...: output to the log, PASS/FAIL into the results
  local name="$1"; shift
  if "$@" </dev/null; then echo "$name PASS" >>"$RESULTS"; else echo "$name FAIL" >>"$RESULTS"; bad=1; fi
}
echo "weekly-drills: $(date -u +%FT%TZ) graph rebuild drill"
run neo4j-drill "$NEO4J_DRILL" --yes
# The reboot drill takes the whole stack down for a minute or two: MONTHLY (the first Sunday: day of month <= 7), and only when the busy
# check answers with an explicit positive (exit 3 and the word `quiet`). Busy (0), cannot tell (2), a crash, a missing file: it does not run.
DAY="${DRILL_DAY:-$(date +%d)}"
SKIP="${AGENT_INFRA_DATA:-$HOME/Library/Application Support/agent-infra}/run/restart-drill.skip"
if [ "$((10#$DAY))" -gt 7 ]; then
  echo "weekly-drills: restart drill not due (it runs on the first Sunday of the month)"
elif [ "$(cat "$SKIP" 2>/dev/null)" = "$(date +%F)" ]; then
  echo "weekly-drills: restart drill SKIPPED: skipped once on Ayman's word"
else
  why="$($BUSY </dev/null 2>/dev/null)"; quiet=$?
  if [ "$quiet" = 3 ] && [ "$why" = quiet ]; then
    echo "weekly-drills: quiet: simulated reboot drill"
    run restart-drill "$RESTART_DRILL" --yes
  else
    echo "weekly-drills: restart drill SKIPPED: ${why:-the busy check did not answer} (not quiet, or it could not tell; it ages until a quiet night)"
  fi
fi
echo "weekly-drills: new-team wake drill"
if [ -n "${WAKE_DRILL:-}" ]; then run team-wake-drill "$WAKE_DRILL"; else run team-wake-drill uv run --frozen --no-dev python "$HERE/team_wake_e2e.py"; fi
echo "weekly-drills:" "$(tr '\n' ' ' <"$RESULTS")"
post() {
  # shellcheck disable=SC2086
  if [ -n "$POST" ]; then $POST "$1"; else uv run --frozen --no-dev python "$HERE/selftest_post.py" "$1"; fi
}
post "$RESULTS" || { echo "weekly-drills: could not post the summary to #ops" >&2; bad=1; }
exit "$bad"
