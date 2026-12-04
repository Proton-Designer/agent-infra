#!/usr/bin/env bash
# send-to-agent.sh — send a message to a tmux Claude Code pane and VERIFY it was submitted.
#
#
# Usage: send-to-agent.sh <tmux-target> (--card <id> | --review <id> | --new "<title>" [--spec <file>] | --no-card) "<message>" [msg-dir]
#        send-to-agent.sh <tmux-target> (--card <id> | --review <id> | --new "<title>" [--spec <file>] | --no-card) @/abs/path/to/file.txt
# - EVERY REVIEW REQUEST uses --review <id>: the member is named that card's reviewer and a card in progress is put in review by
#   the request itself (CARD-TRUTH B4: the verdict is refused on a card that is not in review); a card in backlog or blocked is not
#   moved; nothing is reassigned, and the assignee is refused as reviewer.
# - A TASK is a pipeline card: --card an existing one, --new makes one for the member whose window this is (prints the id); the
#   card goes in progress and the message ends with "(card <id>)". --no-card is for non-task chat (answers, FYI). One of the
#   three is required. --card sent to another member than its assignee: a card in backlog or in
#   progress becomes theirs (unless they are its reviewer); a card in review names them its reviewer and stays as it was.
#   --spec names the new card's spec file: its done_when / may_touch / return_format lines go into the card (default: the
#   @file or the long message's file). A hub that cannot be reached (or an old hub-card) never holds a message: it is delivered, with a warning.
# - Messages longer than 500 chars are written to <msg-dir>/msg-<epoch>.txt (default: $SD/wip or /tmp)
#   and replaced by a one-line pointer: "[From the Opus LEAD] DO: read <file> …" when the lead sends,
#   or "[From <window>] MESSAGE: read <file> in full." when an engineer sends (every engineer report once
#   arrived labeled as from the lead). Sender = $SENDER, else the caller's tmux window name.
# - @file sends the same one-line pointer to that file.
# - After sending it presses Enter, then checks for up to ~20s that the input box no longer holds
#   '[Pasted text' / the message; if it does, it presses Enter again (up to 3 times).
# Prints DELIVERED or STUCK (exit 0 / 3).
set -u
card=""; title=""; nocard=""; given=0; specfile=""; flag="--card"
args=()
while [ $# -gt 0 ]; do
  case "$1" in
    --card) [ $# -ge 2 ] && [ -n "$2" ] || { echo "--card needs an id" >&2; exit 2; }; card="$2"; given=$((given+1)); shift 2 ;;
    --review) [ $# -ge 2 ] && [ -n "$2" ] || { echo "--review needs a card id" >&2; exit 2; }; card="$2"; flag="--review"; given=$((given+1)); shift 2 ;;
    --new) [ $# -ge 2 ] && [ -n "$2" ] || { echo "--new needs a title" >&2; exit 2; }; title="$2"; given=$((given+1)); shift 2 ;;
    --spec) [ $# -ge 2 ] && [ -r "$2" ] && [ -f "$2" ] || { echo "--spec needs a readable file" >&2; exit 2; }
      specfile="$(cd "$(dirname "$2")" && pwd)/$(basename "$2")"; shift 2 ;;
    --no-card) nocard=1; given=$((given+1)); shift ;;
    *) args+=("$1"); shift ;;
  esac
done
set -- ${args[@]+"${args[@]}"}
sender="${SENDER:-}"
if [ -z "$sender" ] && [ -n "${TMUX_PANE:-}" ]; then sender=$(tmux display-message -p -t "$TMUX_PANE" '#W' 2>/dev/null); fi
if [ -z "$sender" ] || [ "$sender" = "lead" ]; then
  pointer() { printf '[From the Opus LEAD] DO: read %s in full, then do exactly what it says.' "$1"; }
else
  pointer() { printf '[From %s] MESSAGE: read %s in full.' "$sender" "$1"; }
fi
target="${1:?tmux target}"; msg="${2:?message or @file}"
# Direction is fixed: the lead types into ENGINEER panes; engineers reach the lead ONLY with the
# SendMessage tool. Typing into the lead's pane merges into whatever the user is typing there.
case "$target" in
  *:lead|*:lead.*|lead) echo "REFUSED: never type into the lead's pane (the user types there). Engineers report with the SendMessage tool." >&2; exit 4 ;;
esac
if [ -n "$sender" ] && [ "$sender" != "lead" ]; then
  echo "REFUSED: only the lead types into panes. Report to the lead with the SendMessage tool." >&2; exit 4
fi
# default msg dir: $SD/wip, else the newest run folder under this repo (an unset SD sent files to /tmp/wip,
# which engineers rightly distrust), else /tmp/wip
if [ -z "${SD:-}" ]; then SD=$(ls -td "$(git rev-parse --show-toplevel 2>/dev/null || pwd)"/.claude/overnight/run-*/ 2>/dev/null | head -1); SD="${SD%/}"; fi
if [ "$given" -ne 1 ]; then
  echo "REFUSED: say what card this task is: --card <id>, --review <id>, --new \"<title>\", or --no-card for chat that is no task." >&2; exit 5
fi
if [ -n "$specfile" ] && [ -z "$title" ]; then echo "REFUSED: --spec goes with --new" >&2; exit 5; fi
dir="${3:-${SD:-/tmp}/wip}"
mkdir -p "$dir" 2>/dev/null || dir=/tmp
if [[ "$msg" == @* ]]; then
  f="${msg#@}"; msg="$(pointer "$f")"
elif [ "${#msg}" -gt 500 ]; then
  # unique per target+call (same-second sends overwrote each other)
  f="$dir/msg-${target//[:.]/-}-$(date +%H%M%S)-$$-$RANDOM.txt"
  printf '%s\n' "$msg" > "$f"
  msg="$(pointer "$f")"
fi
# the card first: a refusal sends nothing
if [ -z "$nocard" ]; then
  member=$(tmux display-message -p -t "$target" '#W' 2>/dev/null); member="${member:-${target##*:}}"
  root=$(git rev-parse --path-format=absolute --git-common-dir 2>/dev/null); root="${root%/.git}"
  hubcard="${HUB_CARD:-$(command -v hub-card || echo "${root:-.}/.agent-team/bin/hub-card")}"
  if [ -n "$card" ]; then what=("$flag" "$card"); else
    what=(--new "$title")
    spec="${2#@}"; [[ "$2" == @* ]] || spec="${f:-}"
    spec="${specfile:-$spec}"
    [ -n "$spec" ] && what+=(--spec "$spec")
  fi
  got=$("$hubcard" sent "$member" "${what[@]}"); rc=$?
  case "$rc" in
    0) msg="$msg (card $got)"; echo "CARD $got" ;;
    2|4|126|127) echo "WARNING: the hub did not record this task (no card move). Delivering anyway." >&2
       [ -n "$card" ] && msg="$msg (card $card)" ;;
    *) echo "REFUSED: the hub did not accept the card; nothing was sent." >&2; exit 5 ;;
  esac
fi
# a pane in copy mode (user scrolled with the mouse) blocks send-keys -l indefinitely: leave it first
[ "$(tmux display -p -t "$target" '#{pane_in_mode}' 2>/dev/null)" = 1 ] && tmux send-keys -t "$target" -X cancel
tmux send-keys -t "$target" -l "$msg"; sleep 1; tmux send-keys -t "$target" Enter
probe="${msg:0:40}"
for i in 1 2 3 4 5 6 7 8 9 10; do
  sleep 2
  # the input box = the LAST '❯' prompt line (+3); earlier '❯' lines are echoed messages in the transcript
  cap=$(tmux capture-pane -p -t "$target"); n=$(grep -n '^❯' <<<"$cap" | tail -1 | cut -d: -f1)
  box=$(tail -n +"${n:-1}" <<<"$cap" | head -4)
  if ! grep -q 'Pasted text' <<<"$box" && ! grep -qF "${probe:0:25}" <<<"$box"; then echo "DELIVERED $target"; exit 0; fi
  [ $((i % 3)) -eq 0 ] && tmux send-keys -t "$target" Enter
done
echo "STUCK $target (input box still holds the message; if the pane is mid-turn it is QUEUED and will run after the turn)"; exit 3
