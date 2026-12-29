#!/usr/bin/env bash
# compact-agent.sh -- compact an interactive Claude Code session running in tmux, at a safe point.
#
# Usage: compact-agent.sh <tmux-target> "<focus line>" [state-file] [rules-card]
#   <tmux-target>  e.g. agent-infra:eng1, or "$TMUX_PANE" to compact YOURSELF. When compacting yourself,
#                  write your own state first, then run this in the background (run_in_background)
#                  right before ending your turn; it waits until your session is idle.
#   state-file     the agent's RESUME_PLAN-<name>.md. If given, the agent is first asked to write its
#                  state (and update its LANE file) and end its turn. Omit it for self-compaction.
#   rules-card     RULES-CARD.md to re-read after compaction. Defaults to $OVERNIGHT_RULES_CARD, then
#                  to RULES-CARD.md next to the state file.
#
# How: hub_teams/typeonce.py types into the pane (never into a half-typed line); "idle" = the pane shows no "esc to interrupt"/"Compacting"
# on 3 consecutive checks. Steps: wait idle → (optional) checkpoint → /compact → confirm ("Compacted"
# marker or ctx% drops to <=5%; waits up to 20 min while compaction is visibly running) → tell the
# agent to re-read its files. Exits non-zero on timeout or when compaction truly stopped.
set -uo pipefail
[ $# -ge 2 ] || { sed -n '2,15p' "$0"; exit 1; }
T="$1"; FOCUS="$2"; STATE="${3:-}"
RULES="${4:-${OVERNIGHT_RULES_CARD:-}}"
if [ -z "$RULES" ] && [ -n "$STATE" ]; then RULES="$(dirname "$STATE")/RULES-CARD.md"; fi

# Busy = mid-turn. Current Claude Code shows a spinner line like "✢ Architecting… (3m 58s · …)" and no
# longer prints "esc to interrupt"; also treat queued input ("Press up to edit queued messages") as busy.
# (the old pattern saw a busy pane as idle, sent the checkpoint + /compact
# mid-turn, then reported "COMPACT NOT CONFIRMED" after 90s.)
busy() { tmux capture-pane -p -t "$T" | tail -12 | grep -qiE "esc to interrupt|Compacting|…[[:space:]]+\(|queued messages"; }
wait_idle() { # $1 = timeout seconds
  local limit=$1 ok=0 waited=0
  while [ $waited -lt "$limit" ]; do
    if busy; then ok=0; else ok=$((ok+1)); [ $ok -ge 3 ] && return 0; fi
    sleep 2; waited=$((waited+2))
  done
  return 1
}
# TYPE-ONCE: typing goes through hub_teams/typeonce.py only (an empty box, nobody at the keys, one guarded command)
ONCE="${TYPEONCE:-$(cd "$(dirname "$0")" && pwd)/../../hub_teams/typeonce.py}"
[ -f "$ONCE" ] || ONCE="$HOME/Library/Application Support/agent-infra/deploy/hub_teams/typeonce.py"
[ -f "$ONCE" ] || { echo "hub_teams/typeonce.py not found (set TYPEONCE)" >&2; exit 2; }
send() { python3 "$ONCE" --target "$T" --wait 900 -- "$1" >/dev/null || { echo "NOT SENT to $T: $1"; exit 6; }; }

tmux has-session -t "${T%%:*}" 2>/dev/null || tmux display-message -p -t "$T" >/dev/null 2>&1 || { echo "no tmux target $T"; exit 2; }
wait_idle 1800 || { echo "TIMEOUT waiting for $T to go idle"; exit 3; }

if [ -n "$STATE" ]; then
  send "COMPACTION CHECKPOINT: (1) write your complete current state (task + stage, commits, uncommitted files, exact next step, decisions, assumptions) to $STATE with the Write tool; (2) append any new lane pattern/gotcha/location to your LANE file in $(dirname "$STATE"); then end your turn. Do not start anything else."
  sleep 5; wait_idle 900 || { echo "TIMEOUT waiting for $T to write state"; exit 4; }
fi

send "/compact $FOCUS"
# Confirm compaction. A long session can take well over 5 minutes to compact, so don't give up on
# a fixed short timer ( the old 5-minute loop reported "not confirmed" while
# /compact was still at 85%, and the follow-up re-read message never went out). Success = the
# "Compacted" marker in scrollback OR the statusline's "ctx NN%" dropping to <=5%. Keep waiting
# while compaction is visibly running; report failure only if the pane has been idle for 90s with
# no compaction in progress and no success signal (it truly stopped), or after 20 minutes.
ctx_pct() { tmux capture-pane -p -t "$T" | grep -o 'ctx [0-9]*%' | tail -1 | tr -dc '0-9'; }
compacting() { tmux capture-pane -p -t "$T" | tail -12 | grep -qE "Compacting|▰"; }
BEFORE=$(ctx_pct)
confirmed=0; stalled=0; waited=0
while [ $waited -lt 1200 ]; do
  sleep 5; waited=$((waited + 5))
  if tmux capture-pane -p -S -80 -t "$T" | grep -q "Compacted"; then confirmed=1; break; fi
  NOW=$(ctx_pct)
  if [ -n "$BEFORE" ] && [ -n "$NOW" ] && [ "$BEFORE" -gt 5 ] && [ "$NOW" -le 5 ]; then confirmed=1; break; fi
  if compacting || busy; then stalled=0; else stalled=$((stalled + 5)); fi
  [ $stalled -ge 90 ] && break
done
if [ $confirmed != 1 ]; then
  if compacting; then state="still compacting"; else state="idle, no compaction running"; fi
  echo "COMPACT NOT CONFIRMED for $T after ${waited}s ($state; ctx before=${BEFORE:-?} now=$(ctx_pct))"
  exit 5
fi
wait_idle 120

if [ -z "$STATE" ] && [ "$T" != "${TMUX_PANE:-}" ]; then
  # without a state file (the agent already checkpointed) no resume went out and the engineer sat idle.
  send "You were just compacted. Re-read in full: ${RULES:-your RULES-CARD} and your RESUME_PLAN in the run folder, then continue exactly where you left off (the focus line above lists your next steps). Only if you truly have no next task, tell the lead in 1 line."
fi
if [ -n "$STATE" ]; then
  send "You were just compacted. Re-read in full: ${RULES:-your RULES-CARD}, $STATE, and your LANE and ASSIGN files in $(dirname "$STATE"). Then continue exactly where you left off. If your task was finished, START the next task in your queue (per RESUME_PLAN / the board) without waiting; only if you truly have no next task, tell the lead in 1 line."
fi
echo "COMPACTED $T at $(date +%H:%M:%S)"
