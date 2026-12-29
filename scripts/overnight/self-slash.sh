#!/bin/bash
# Run a Claude Code slash command in THIS session's own tmux pane (e.g. /remote-control, /compact).
# Usage: self-slash.sh "/remote-control" [pane]   (pane defaults to the pane of $TMUX_PANE)
# Works while the session is mid-turn: the text is queued and runs when the turn ends. Never waits for "idle".
# Sends the command ALONE (nothing else typed before or after), then verifies it reached the input or queue.
set -euo pipefail
cmd="$1"; pane="${2:-${TMUX_PANE:-}}"
[ -n "$pane" ] || { echo "no pane: run inside tmux or pass one" >&2; exit 2; }
case "$cmd" in /*) ;; *) echo "not a slash command: $cmd" >&2; exit 2;; esac
# TYPE-ONCE: typing goes through hub_teams/typeonce.py only (an empty box, nobody at the keys, one guarded command)
ONCE="${TYPEONCE:-$(cd "$(dirname "$0")" && pwd)/../../hub_teams/typeonce.py}"
[ -f "$ONCE" ] || ONCE="$HOME/Library/Application Support/agent-infra/deploy/hub_teams/typeonce.py"
[ -f "$ONCE" ] || { echo "hub_teams/typeonce.py not found (set TYPEONCE)" >&2; exit 2; }
# --allow-busy: this is the session's OWN pane, mid-turn by definition; the box must still be empty and no dialog up
python3 "$ONCE" --target "$pane" --allow-busy --wait 20 -- "$cmd" >/dev/null || exit 3
sleep 2
if tmux capture-pane -p -t "$pane" | grep -qF "$cmd"; then echo "SENT: $cmd (queued or running in $pane)"; else echo "UNVERIFIED: $cmd not visible in $pane" >&2; exit 4; fi
