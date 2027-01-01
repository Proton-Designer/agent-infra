#!/usr/bin/env bash
# Reboot-survival drill (Definition of done), SIMULATED: a real reboot would strand a FileVault Mini at the unlock
# screen (docs/runbooks/production.md "Boot behaviour"), so the same chain is exercised with launchctl instead.
#   scripts/drill-restart.sh --dry-run    print which services it would touch, change nothing
#   scripts/drill-restart.sh --yes        run it. EVERYTHING goes down for a minute or two: hub, brain, Neo4j, ollama,
#                                         tailscaled (so remote access too), hub-node, mini-worker. Run it from the Mini's console
#                                         or a session that can survive that (not from an agent riding the hub).
# Phase A  bootout every loaded service (reverse install order), then bootstrap in install order
#          (tailscaled, neo4j, ollama, hub, brain-mcp, brain-indexer, hub-node, mini-worker, others, backup),
#          then wait for `prod.sh status` = ok and `tailscale-expose.sh check --require` (+ --require-neo4j/-ssh/-vnc for the
#          private forwards that were up BEFORE the drill) = ok.
# Phase B  kill -9 each KeepAlive service once and confirm launchd brings it back with a new pid.
# Output   a PASS/FAIL/SKIP table; exit 0 only if nothing FAILed. Anything booted out is ALWAYS bootstrapped again on exit.
# Evidence: every real run writes $DRILL_EVIDENCE_DIR/drill-restart-<UTC time>.txt (first line `RESULT: PASS|FAIL`).
# DRILL_SELF_LABEL: space-separated LaunchAgent labels never touched (the scheduled job that runs this drill, the daily self-test).
# A scheduled job (no KeepAlive) that is RUNNING right now is also left alone, so a drill never kills a job mid-run.
# Env overrides (tests): LAUNCHCTL, KILL_BIN, PROD_SH, TS_EXPOSE, AGENTS_DIR, POLL_S, STATUS_WAIT_S, KILL_WAIT_S, DRILL_EVIDENCE_DIR.
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd -P)"
LIB="$HERE/drill_lib.py"
# shellcheck source=../integrations/launchd/lib.sh
. "$HERE/../integrations/launchd/lib.sh"  # launchd_off: "off on purpose" notes, so that nothing loads a job again under the drill
LAUNCHCTL="${LAUNCHCTL:-launchctl}"
KILL_BIN="${KILL_BIN:-kill}"
PROD_SH="${PROD_SH:-$HERE/prod.sh}"
TS_EXPOSE="${TS_EXPOSE:-$HERE/tailscale-expose.sh}"
AGENTS_DIR="${AGENTS_DIR:-${AGENT_INFRA_AGENTS:-$HOME/Library/LaunchAgents}}"
EVIDENCE_DIR="${DRILL_EVIDENCE_DIR:-${AGENT_INFRA_DATA:-$HOME/Library/Application Support/agent-infra}/drills}"
POLL_S="${POLL_S:-3}"
STATUS_WAIT_S="${STATUS_WAIT_S:-240}"
KILL_WAIT_S="${KILL_WAIT_S:-90}"
UID_="$(id -u)"
dry=0; yes=0
for a in "$@"; do
  case "$a" in
    --dry-run) dry=1 ;; --yes) yes=1 ;;
    -h|--help) sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "drill-restart: unknown option $a" >&2; exit 2 ;;
  esac
done

# Install order. Neo4j runs as com.agent-infra.neo4j (KeepAlive, TASK-052); brew's legacy labels differ by version (sh.brew.* or homebrew.mxcl.*) and are still looked up.
ORDER=(com.agent-infra.tailscaled com.agent-infra.neo4j sh.brew.neo4j homebrew.mxcl.neo4j sh.brew.ollama homebrew.mxcl.ollama
       com.agent-infra.hub com.agent-infra.brain-mcp com.agent-infra.brain-indexer com.agent-infra.hub-node com.agent-infra.mini-worker)
LAST=com.agent-infra.backup
LABELS=()
in_list() { local x; for x in "${LABELS[@]:-}"; do [ "$x" = "$1" ] && return 0; done; return 1; }
for l in "${ORDER[@]}"; do [ -f "$AGENTS_DIR/$l.plist" ] && LABELS+=("$l"); done
for f in "$AGENTS_DIR"/com.agent-infra.*.plist; do
  [ -e "$f" ] || continue
  l="$(basename "$f" .plist)"
  [ "$l" = "$LAST" ] && continue
  case " ${DRILL_SELF_LABEL:-} " in *" $l "*) continue ;; esac  # the jobs named here (the one running this drill, the daily self-test...): never booted out
  in_list "$l" || LABELS+=("$l")
done
[ -f "$AGENTS_DIR/$LAST.plist" ] && LABELS+=("$LAST")

loaded() { "$LAUNCHCTL" print "gui/$UID_/$1" >/dev/null 2>&1; }
pid_of() { "$LAUNCHCTL" print "gui/$UID_/$1" 2>/dev/null | awk '/^[[:space:]]*pid =/ {print $3; exit}'; }
keepalive() { grep -q '<key>KeepAlive</key>' "$AGENTS_DIR/$1.plist" 2>/dev/null; }

if [ "$dry" = 1 ]; then
  echo "drill-restart PLAN (nothing is changed by --dry-run); services found in $AGENTS_DIR:"
  [ "${#LABELS[@]}" -gt 0 ] || echo "  (none)"
  for l in "${LABELS[@]:-}"; do
    [ -n "$l" ] || continue
    st="not loaded: skipped"; loaded "$l" && st="loaded"
    ka="no KeepAlive: not kill-tested"; keepalive "$l" && ka="kill -9 test"
    echo "  $l  [$st; $ka]"
  done
  echo "Phase A: bootout (reverse order) -> bootstrap (order above) -> wait for '$PROD_SH status' and '$TS_EXPOSE check --require'"
  echo "Phase B: kill -9 each running KeepAlive service once; launchd must give it a new pid within ${KILL_WAIT_S}s"
  exit 0
fi
[ "$yes" = 1 ] || { echo "drill-restart: this takes the WHOLE stack down for a minute or two. Rerun with --yes (or --dry-run)." >&2; exit 2; }
[ "${#LABELS[@]}" -gt 0 ] || { echo "drill-restart: no services found in $AGENTS_DIR" >&2; exit 1; }

TMP="$(mktemp -d "${TMPDIR:-/tmp}/drill-restart.XXXXXX")"
ROWS="$TMP/rows"; : >"$ROWS"
DOWN=()   # labels we booted out and have not yet bootstrapped again
ACTIVE=() # the loaded services found at the start, in install order (restore_all walks this)
row() { printf '%s\t%s\t%s\n' "$1" "$2" "$3" >>"$ROWS"; }
boot_up() {  # bootstrap one label if it is down; up to 3 tries (a bootstrap right after a bootout can fail with EIO / "in progress")
  local n
  for n in 1 2 3; do
    if "$LAUNCHCTL" bootstrap "gui/$UID_" "$AGENTS_DIR/$1.plist" >/dev/null 2>&1 || loaded "$1"; then launchd_off clear "$1"; return 0; fi
    sleep "$POLL_S"
  done
  launchd_off write "$1" --until now --why "the restart drill could not load it again"
  return 1
}
restore_all() {  # install order (ACTIVE), only the labels still in DOWN: the same order as the normal path
  local l d still
  for l in "${ACTIVE[@]:-}"; do
    [ -n "$l" ] || continue
    still=0; for d in "${DOWN[@]:-}"; do [ "$d" = "$l" ] && still=1; done
    [ "$still" = 1 ] || continue
    if loaded "$l"; then launchd_off clear "$l"; continue; fi
    boot_up "$l" || echo "drill-restart: WARNING could not bootstrap $l again: $LAUNCHCTL bootstrap gui/$UID_ $AGENTS_DIR/$l.plist" >&2
  done
  DOWN=()
}
trap 'restore_all; rm -rf "$TMP"' EXIT

# ---- Phase A: simulated reboot
for l in "${LABELS[@]}"; do
  if ! loaded "$l"; then row "A:$l" SKIP "not loaded before the drill"
  elif ! keepalive "$l" && [ -n "$(pid_of "$l")" ]; then row "A:$l" SKIP "a scheduled job that is running right now: left alone"
  else ACTIVE+=("$l"); fi
done
[ "${#ACTIVE[@]}" -gt 0 ] || { row "A:services" FAIL "nothing is loaded: nothing to drill"; python3 "$LIB" table <"$ROWS"; exit 1; }

# The PRIVATE forwards (Neo4j 7473/7687, ssh 22, vnc 5900) live in tailscaled's serve config: record which ones are up
# now, and require exactly those again after the restart (eng2 S3), not only the funnel.
TS_CHECK=("$TS_EXPOSE" check --require)
PORTS_BEFORE="$("$TS_EXPOSE" ports 2>/dev/null)" || PORTS_BEFORE=""
for kv in neo4j:--require-neo4j ssh:--require-ssh vnc:--require-vnc; do
  [[ "$PORTS_BEFORE" == *"${kv%%:*}=on"* ]] && TS_CHECK+=("${kv#*:}")
done
echo ">> private forwards before the drill: ${PORTS_BEFORE:-unknown (tailscale-expose.sh ports failed: only the funnel is required)}"

echo ">> A. bootout (reverse order)"
for ((i=${#ACTIVE[@]}-1; i>=0; i--)); do
  l="${ACTIVE[$i]}"
  launchd_off write "$l" --until +900 --why "restart drill"
  if "$LAUNCHCTL" bootout "gui/$UID_/$l" >/dev/null 2>&1; then DOWN+=("$l"); else launchd_off clear "$l"; row "A:bootout $l" FAIL "launchctl bootout failed"; fi
done
sleep "$POLL_S"
echo ">> A. bootstrap (install order)"
for l in "${ACTIVE[@]}"; do
  already=0; for d in "${DOWN[@]:-}"; do [ "$d" = "$l" ] && already=1; done
  [ "$already" = 1 ] || continue
  if boot_up "$l"; then
    NEW=(); for d in "${DOWN[@]:-}"; do [ -n "$d" ] && [ "$d" != "$l" ] && NEW+=("$d"); done
    DOWN=("${NEW[@]:-}")
    row "A:bootstrap $l" PASS "loaded again"
  else
    row "A:bootstrap $l" FAIL "launchctl bootstrap failed"
  fi
  sleep "$POLL_S"
done

wait_ok() {  # wait_ok NAME CMD...: poll CMD until it succeeds or STATUS_WAIT_S passes
  local name="$1"; shift
  local waited=0
  until "$@" >"$TMP/last.out" 2>&1; do
    waited=$(awk -v w="$waited" -v p="$POLL_S" 'BEGIN{print w+p}')
    if awk -v w="$waited" -v m="$STATUS_WAIT_S" 'BEGIN{exit !(w>m)}'; then
      row "$name" FAIL "not ok after ${STATUS_WAIT_S}s: $(tail -n 3 "$TMP/last.out" | tr '\n' ' ' | cut -c1-200)"
      return 1
    fi
    sleep "$POLL_S"
  done
  row "$name" PASS "ok"
}
echo ">> A. waiting for prod.sh status and the exposure check"
wait_ok "A:prod.sh status" "$PROD_SH" status
wait_ok "A:tailscale-expose check (${TS_CHECK[*]:2})" "${TS_CHECK[@]}"

# ---- Phase B: kill -9 each KeepAlive service once
echo ">> B. kill -9 every KeepAlive service once"
for l in "${ACTIVE[@]}"; do
  if ! keepalive "$l"; then row "B:$l" SKIP "no KeepAlive in the plist (a scheduled job, not a daemon)"; continue; fi
  old="$(pid_of "$l")"
  if [ -z "$old" ]; then row "B:$l" SKIP "not running (no pid)"; continue; fi
  "$KILL_BIN" -9 "$old" 2>/dev/null || { row "B:$l" FAIL "could not kill pid $old"; continue; }
  waited=0; new=""
  while :; do
    new="$(pid_of "$l")"
    [ -n "$new" ] && [ "$new" != "$old" ] && break
    waited=$(awk -v w="$waited" -v p="$POLL_S" 'BEGIN{print w+p}')
    awk -v w="$waited" -v m="$KILL_WAIT_S" 'BEGIN{exit !(w>m)}' && break
    sleep "$POLL_S"
  done
  if [ -n "$new" ] && [ "$new" != "$old" ]; then row "B:$l" PASS "killed pid $old, launchd restarted it as $new"
  else row "B:$l" FAIL "pid $old killed but launchd did not bring it back within ${KILL_WAIT_S}s"; fi
done
echo ">> B. final status"
wait_ok "B:prod.sh status" "$PROD_SH" status
wait_ok "B:tailscale-expose check (${TS_CHECK[*]:2})" "${TS_CHECK[@]}"

restore_all
python3 "$LIB" table <"$ROWS" | tee "$TMP/table.txt"
rc=${PIPESTATUS[0]}
python3 "$LIB" evidence "$EVIDENCE_DIR" drill-restart "$rc" "$TMP/table.txt" || echo "drill-restart: WARNING could not write the evidence file" >&2
exit "$rc"
