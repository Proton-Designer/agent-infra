#!/bin/bash
# Run a Claude Code slash command in THIS session's own tmux pane (e.g. /remote-control, /compact).
# Usage: self-slash.sh "/remote-control" [pane]   (pane defaults to the pane of $TMUX_PANE)
# Works while the session is mid-turn: the text is queued and runs when the turn ends. Never waits for "idle".
# Sends the command ALONE (nothing else typed before or after), then verifies it reached the input or queue.
set -euo pipefail
cmd="$1"; pane="${2:-${TMUX_PANE:-}}"
[ -n "$pane" ] || { echo "no pane: run inside tmux or pass one" >&2; exit 2; }
case "$cmd" in /*) ;; *) echo "not a slash command: $cmd" >&2; exit 2;; esac
before=$(tmux capture-pane -p -t "$pane" | grep '^❯' | tail -1 | LC_ALL=C tr -cd '[:print:]')
if printf '%s' "$before" | LC_ALL=C grep -q '[A-Za-z0-9]'; then
  echo "REFUSED: the input box already has text (someone may be typing): $before" >&2; exit 3
fi
tmux send-keys -t "$pane" -l "$cmd"; sleep 0.5; tmux send-keys -t "$pane" Enter; sleep 2
if tmux capture-pane -p -t "$pane" | grep -qF "$cmd"; then echo "SENT: $cmd (queued or running in $pane)"; else echo "UNVERIFIED: $cmd not visible in $pane" >&2; exit 4; fi
