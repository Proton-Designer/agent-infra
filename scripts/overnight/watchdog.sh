#!/usr/bin/env bash
# watchdog.sh -- zero-token liveness guard for an unattended run. Run it with nohup, in the background.
#
# Usage: watchdog.sh <run-dir> <tmux-session> <hard-stop "YYYY-MM-DD HH:MM"> [idle-minutes=20]
# Every 60s it checks the lead pane (<tmux-session>:lead). If the lead has been idle (no
# "esc to interrupt"/"Compacting" on screen) for idle-minutes, and the run is not paused
# (<run-dir>/PAUSE absent), not shut down (<run-dir>/briefing.html absent) and before the hard stop,
# it sends the lead a checkpoint nudge (hub_teams/typeonce.py). It also relaunches caffeinate if it died.
# It never touches engineers directly; the lead decides what to do. Log: <run-dir>/logs/watchdog.log
set -uo pipefail
SD="$1"; S="$2"; STOP="$3"; IDLE_MIN="${4:-20}"
stop_epoch=$(date -j -f "%Y-%m-%d %H:%M" "$STOP" +%s 2>/dev/null || date -d "$STOP" +%s)  # BSD (macOS) || GNU (Linux/WSL)
KA="$(dirname "$0")/keep-awake.sh"
[ -f "$KA" ] || KA="$HOME/.claude/skills/overnight-session/scripts/keep-awake.sh"
# TYPE-ONCE: typing goes through hub_teams/typeonce.py only (an empty box, nobody at the keys, one guarded command)
ONCE="${TYPEONCE:-$(cd "$(dirname "$0")" && pwd)/../../hub_teams/typeonce.py}"
[ -f "$ONCE" ] || ONCE="$HOME/Library/Application Support/agent-infra/deploy/hub_teams/typeonce.py"
[ -f "$ONCE" ] || { echo "hub_teams/typeonce.py not found (set TYPEONCE)" >&2; exit 2; }
log() { printf '%s %s\n' "$(date +%H:%M:%S)" "$1" >> "$SD/logs/watchdog.log"; }
idle_since=$(date +%s)
log "watchdog start: session=$S stop=$STOP idle=${IDLE_MIN}m pid=$$"
while :; do
  now=$(date +%s)
  # Caffeinate failsafe: the lead kills caffeinate as its last shutdown command. If it did not,
  # kill it 15 min after the briefing appears, or 2h after the hard stop no matter what, so the Mac can sleep.
  if [ -f "$SD/briefing.html" ]; then
    log "briefing exists: waiting 15 min for the lead to finish shutdown"; sleep 900
    log "failsafe: $("$KA" stop "$SD")"
    exit 0
  fi
  if [ "$now" -gt $((stop_epoch + 7200)) ]; then
    log "failsafe: hard stop +2h: $("$KA" stop "$SD")"
    exit 0
  fi
  tmux has-session -t "$S" 2>/dev/null || { log "tmux session gone: exit"; exit 1; }
  if ! kill -0 "$(cat "$SD/caffeinate.pid" 2>/dev/null)" 2>/dev/null; then
    log "keep-awake was down: $("$KA" check "$SD" 2>&1 | tr '\n' ' ')"
  fi
  # a 60s poll misses short lead turns; any change in the lead pane since the last poll also counts as activity
  cur_hash=$(tmux capture-pane -p -t "$S:lead" | md5 -q 2>/dev/null || tmux capture-pane -p -t "$S:lead" | md5sum | cut -c1-32)
  if [ "${cur_hash}" != "${last_hash:-}" ]; then last_hash=$cur_hash; idle_since=$now; fi
  if tmux capture-pane -p -t "$S:lead" | tail -12 | grep -qiE "esc to interrupt|Compacting|…[[:space:]]+\\(|queued messages"; then
    idle_since=$now
  elif [ -f "$SD/PAUSE" ]; then
    idle_since=$now   # don't count paused time as lead idle time (it nudged the moment PAUSE was lifted)
  elif [ $((now - idle_since)) -ge $((IDLE_MIN * 60)) ]; then
    if [ "$now" -lt "$stop_epoch" ]; then
      msg="WATCHDOG: you have been idle ${IDLE_MIN}+ min. Run a checkpoint now (INSTRUCTIONS §7): board, engineers' panes (are they working or waiting on you?), compaction, usage. Dispatch or unblock work; if everything is genuinely waiting, say why in LOG.md."
    else
      msg="WATCHDOG: the hard stop has passed. Start the shutdown sequence now (INSTRUCTIONS §8) if you have not."
    fi
    # his pane: never into a half-typed line, never while he is at the keys; the next minute tries again
    if python3 "$ONCE" --target "$S:lead" -- "$msg" >/dev/null 2>&1; then
      log "nudged lead (idle $(( (now - idle_since) / 60 ))m)"; idle_since=$now
    fi
  fi
  sleep 60
done
