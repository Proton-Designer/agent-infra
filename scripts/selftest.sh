#!/usr/bin/env bash
# Daily self-test (TASK-064): keeps the Definition of done proven every day. Runs ONLY read-only / cheap checks, never the
# destructive drills (no Neo4j wipe, no stack restart):
#   dod-check --json        scripts/dod-check.sh          (read-only; its JSON is saved, mode 0600, to
#                           <data>/selftest/last-dod.json for the console's DoD panel, which never runs it itself)
#   backup-drill            scripts/drill-backup.sh       (read-only, works on a temp copy)
#   funnel-exposure         scripts/tailscale-expose.sh check
#   fallback-access         ... check --require-ssh --require-vnc: the ways in when the hub is down are still published
#   task-roundtrip          scripts/selftest-task.sh      (post/claim/complete a task as selftest; needs no worker, TASK-133)
#   stale-code              scripts/stale-code.sh         (a long-running job older than the last deploy)
# Then posts ONE short line to #ops as the local agent `selftest`: item names + PASS/FAIL only (tool output is
# discarded here, so no detail text can carry a secret). Exit 0 = everything PASS and posted, 1 = a FAIL or the post failed,
# 2 = not set up (no selftest token).
# Token: HUB_TOKEN_SELFTEST, else the Keychain item agent-hub-selftest (account selftest). It is passed on by environment only.
# Env overrides (tests): DOD, DRILL_BACKUP, TSX, FALLBACK, TASKCHECK, STALE, POST, SECURITY, AGENT_INFRA_DATA.
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd -P)"
cd "$HERE/.."
DOD="${DOD:-$HERE/dod-check.sh}"; DRILL_BACKUP="${DRILL_BACKUP:-$HERE/drill-backup.sh}"
TSX="${TSX:-$HERE/tailscale-expose.sh}"; TASKCHECK="${TASKCHECK:-$HERE/selftest-task.sh}"; SECURITY="${SECURITY:-security}"
STALE="${STALE:-$HERE/stale-code.sh}"
FALLBACK="${FALLBACK:-$TSX}"
POST="${POST:-}"  # override for tests; the default is run by post() below so a path with spaces (Application Support) stays one word

TOKEN="${HUB_TOKEN_SELFTEST:-}"
[ -n "$TOKEN" ] || TOKEN="$("$SECURITY" find-generic-password -a selftest -s agent-hub-selftest -w 2>/dev/null || true)"
if [ -z "$TOKEN" ]; then
  echo "selftest: not set up: no HUB_TOKEN_SELFTEST and no Keychain item agent-hub-selftest. Run integrations/launchd/install-selftest.sh for the commands." >&2
  exit 2
fi
export HUB_TOKEN_SELFTEST="$TOKEN"

# A 04:30 run on a sleeping Mac gets a DarkWake of seconds: stay awake for as long as this script lives, and when something
# failed and the Mac slept all the same, say so (CAFFEINATE="" switches the first off; SLEPT overrides the probe in tests).
CAFFEINATE="${CAFFEINATE-/usr/bin/caffeinate}"
if [ -n "$CAFFEINATE" ] && [ -x "$CAFFEINATE" ]; then "$CAFFEINATE" -i -s -w $$ >/dev/null 2>&1 </dev/null & fi
slept() {  # seconds asleep since boot (macOS); 0 when it cannot be told
  if [ -n "${SLEPT:-}" ]; then "$SLEPT"; return; fi
  "${PYTHON3:-python3}" -c 'import time; print(int(time.clock_gettime(time.CLOCK_MONOTONIC_RAW) - time.clock_gettime(time.CLOCK_UPTIME_RAW)))' 2>/dev/null || echo 0
}
SLEPT_BEFORE="$(slept)"
RESULTS="$(mktemp "${TMPDIR:-/tmp}/selftest.XXXXXX")"; trap 'rm -f "$RESULTS"' EXIT
bad=0
item() {  # item NAME cmd...  : run it, throw its output away, record NAME PASS|FAIL
  local name="$1"; shift
  if "$@" >/dev/null 2>&1 </dev/null; then echo "$name PASS" >>"$RESULTS"; else echo "$name FAIL" >>"$RESULTS"; bad=1; fi
}
DATA="${AGENT_INFRA_DATA:-$HOME/Library/Application Support/agent-infra}"; LAST_DOD="$DATA/selftest/last-dod.json"
dod_item() {  # run dod-check --json; PASS/FAIL by its exit code; keep its JSON (only if it is one object) for the console
  local out rc tmp
  out="$(mktemp "${TMPDIR:-/tmp}/selftest-dod.XXXXXX")"
  "$DOD" --json >"$out" 2>/dev/null </dev/null; rc=$?
  # (python3 = /usr/bin/python3 under launchd; if it is missing nothing is saved and the console shows 'no snapshot yet'; an existing directory, e.g. a shared override, is never chmod-ed)
  # keep it only if it parses as exactly one JSON object (a truncated or mixed output is not saved); directory 0700, file 0600
  if "${PYTHON3:-python3}" -c 'import json,sys; sys.exit(0 if isinstance(json.load(open(sys.argv[1])), dict) else 1)' "$out" 2>/dev/null; then
    tmp="$LAST_DOD.tmp.$$"
    { [ -d "$(dirname "$LAST_DOD")" ] || (umask 077; mkdir -p "$(dirname "$LAST_DOD")") && install -m 600 "$out" "$tmp" && mv -f "$tmp" "$LAST_DOD"; } 2>/dev/null || rm -f "$tmp"
  fi
  # SELFTEST-SPLIT: red means BROKEN. How many lines are only STALE / how many agents are retired is said in the line, never as a FAIL
  "${PYTHON3:-python3}" -c 'import json,re,sys
c=json.load(open(sys.argv[1])).get("checks",[])
for k,n in (("STALE",sum(x.get("status")=="STALE" for x in c)),("RETIRED",sum(int(m.group(1)) for x in c if x.get("name")=="retired" for m in [re.match(r"retired: (\d+)",x.get("detail",""))] if m))):
    if n: print(k,n)' "$out" >>"$RESULTS" 2>/dev/null || true
  rm -f "$out"
  if [ "$rc" = 0 ]; then echo "dod-check PASS" >>"$RESULTS"; else echo "dod-check FAIL" >>"$RESULTS"; bad=1; fi
}
# red-team every agent that is DUE first (a new agent or team member, or a report older than 25 days): the check below then
# never fails just because nobody remembered to test a new agent. Nothing due -> nothing runs, no Claude usage.
REDTEAM_DUE="${REDTEAM_DUE:-$HERE/redteam-due.sh}"
item redteam-due "$REDTEAM_DUE"
dod_item
item backup-drill "$DRILL_BACKUP" --yes
# with a public address set, "nothing is published" is a failure too (phase 8)
PROD_ENV="${PROD_ENV:-${AGENT_INFRA_DATA:-$HOME/Library/Application Support/agent-infra}/prod.env}"
REQUIRE=()
grep -qs '^HUB_PUBLIC_BASE_URL=.*https://' "$PROD_ENV" && REQUIRE=(--require)
item funnel-exposure "$TSX" check ${REQUIRE[@]+"${REQUIRE[@]}"}
item fallback-access "$FALLBACK" check --require-ssh --require-vnc
item stale-code "$STALE"
HUB_TOKEN_ADMIN="$TOKEN" item task-roundtrip "$TASKCHECK"   # the check reads the token from its environment
drill_week() { if [ -n "${DRILL_WEEK:-}" ]; then "$DRILL_WEEK"; else (cd "$HERE/.." && .venv/bin/python -m scripts.breakit.weekly check); fi; }
[ ! -e "$DATA/run/drill-week.on" ] || item drill-week drill_week   # the weekly drill on the copy: its last round is clean and rounds go on
if [ "$bad" != 0 ] && [ $(($(slept) - SLEPT_BEFORE)) -gt 30 ] 2>/dev/null; then
  echo "ran-during-sleep NOTE" >>"$RESULTS"   # not a check and not counted: the FAILs above are probably the sleep's
fi

# START-CHAIN I10/I11: the versions are noted; a change is said in the line. After an update of Claude Code the wake drill runs
# tonight when HUB_WAKE_ON_UPDATE=on, else it is only said that it would. VERSIONS="" off.
versions() {
  if [ -n "${VERSIONS-}" ]; then "$VERSIONS"; return; fi
  (cd "$HERE/.." && uv run --frozen --no-dev python -m ops versions)
}
if [ "${VERSIONS-unset}" != "" ]; then
  noted="$(versions)" || { echo "selftest: the versions were not noted (not a check)" >&2; noted=""; }
  printf '%s\n' "$noted" | grep '^UPDATED ' >>"$RESULTS" || true
  case "$noted" in
    *"WAKE-DRILL on"*)
      if [ -n "${WAKE_DRILL:-}" ]; then item team-wake-drill "$WAKE_DRILL"
      else item team-wake-drill uv run --frozen --no-dev python "$HERE/team_wake_e2e.py"; fi ;;
    *"WAKE-DRILL practice"*) echo "selftest: would run the wake drill: Claude Code was updated (HUB_WAKE_ON_UPDATE is not on)" ;;
  esac
fi

echo "selftest:" "$(tr '\n' ' ' <"$RESULTS")"   # names + PASS/FAIL only
post() {
  # shellcheck disable=SC2086
  if [ -n "$POST" ]; then $POST "$1"; else uv run --frozen --no-dev python "$HERE/selftest_post.py" "$1"; fi
}
posted=0
post "$RESULTS" || { echo "selftest: could not post the summary to #ops" >&2; posted=1; }
# SCRIPTS P0, after the report (it can never hold it back): yesterday's cost per card, once a night (measuring only; never a check, never fails the self-test). COST="" off.
cost() {
  if [ -n "${COST-}" ]; then "$COST"; return; fi
  local db="${AGENT_INFRA_DATA:-$HOME/Library/Application Support/agent-infra}/hub/hub.db"
  [ -f "$db" ] || return 0
  (cd "$HERE/.." && uv run --frozen --no-dev python -m hub.cli cost --collect --days 2 --db "$db")
}
if [ "${COST-unset}" != "" ]; then cost || echo "selftest: cost collection failed (not a check)" >&2; fi
# the day's numbers (speed, sizes, refusals), kept 90 days: measuring only, like the cost above. MEASURE="" off.
measure() {
  if [ -n "${MEASURE-}" ]; then "$MEASURE"; return; fi
  [ -f "${AGENT_INFRA_DATA:-$HOME/Library/Application Support/agent-infra}/hub/hub.db" ] || return 0
  (cd "$HERE/.." && uv run --frozen --no-dev python -m ops measure)
}
if [ "${MEASURE-unset}" != "" ]; then measure || echo "selftest: the day's numbers were not taken (not a check)" >&2; fi
[ "$posted" = 0 ] || exit 1
exit "$bad"
