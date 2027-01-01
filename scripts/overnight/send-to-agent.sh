#!/usr/bin/env bash
# send-to-agent.sh — send a message to a tmux Claude Code pane, never into a half-typed line.
#
#
# Usage: send-to-agent.sh <tmux-target> (--card <id> | --review <id> | --second-review <id> | --new "<title>" [--spec <file>] | --no-card) "<message>" [msg-dir]
#        send-to-agent.sh <tmux-target> (--card <id> | --review <id> | --second-review <id> | --new "<title>" [--spec <file>] | --no-card) @/abs/path/to/file.txt
# - EVERY REVIEW REQUEST uses --review <id>: the member is named that card's reviewer and a card in progress is put in review by
#   the request itself (CARD-TRUTH B4: the verdict is refused on a card that is not in review); a card in backlog or blocked is not
#   moved; nothing is reassigned, and the assignee is refused as reviewer.
#   --second-review <id> names the member beside the reviewer the card has: then it needs the verdict of both. (--review again, for
#   somebody else, REPLACES the reviewer.)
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
# - It types only through hub_teams/typeonce.py (run it in the background: a busy pane is waited for).
# - --after <card> / --when-live <card> (with --new): the card waits, so nothing is typed: the message goes into the card and the hub
#   opens it and tells the member. A card the hub did not record is NOT SENT (typing it would start the work at once).
# Prints DELIVERED or NOT SENT (exit 0 / 3).
set -u
card=""; title=""; nocard=""; given=0; specfile=""; flag="--card"; later=()
args=()
while [ $# -gt 0 ]; do
  case "$1" in
    --card) [ $# -ge 2 ] && [ -n "$2" ] || { echo "--card needs an id" >&2; exit 2; }; card="$2"; given=$((given+1)); shift 2 ;;
    --review) [ $# -ge 2 ] && [ -n "$2" ] || { echo "--review needs a card id" >&2; exit 2; }; card="$2"; flag="--review"; given=$((given+1)); shift 2 ;;
    --second-review) [ $# -ge 2 ] && [ -n "$2" ] || { echo "--second-review needs a card id" >&2; exit 2; }; card="$2"; flag="--second-review"; given=$((given+1)); shift 2 ;;
    --new) [ $# -ge 2 ] && [ -n "$2" ] || { echo "--new needs a title" >&2; exit 2; }; title="$2"; given=$((given+1)); shift 2 ;;
    --spec) [ $# -ge 2 ] && [ -r "$2" ] && [ -f "$2" ] || { echo "--spec needs a readable file" >&2; exit 2; }
      specfile="$(cd "$(dirname "$2")" && pwd)/$(basename "$2")"; shift 2 ;;
    --no-card) nocard=1; given=$((given+1)); shift ;;
    --after|--when-live) [ $# -ge 2 ] && [ -n "$2" ] || { echo "$1 needs a card id" >&2; exit 2; }; later=("$1" "$2"); shift 2 ;;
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
  echo "REFUSED: say what card this task is: --card <id>, --review <id>, --second-review <id>, --new \"<title>\", or --no-card for chat that is no task." >&2; exit 5
fi
if [ -n "$specfile" ] && [ -z "$title" ]; then echo "REFUSED: --spec goes with --new" >&2; exit 5; fi
if [ ${#later[@]} -gt 0 ] && [ -z "$title" ]; then echo "REFUSED: --after and --when-live go with --new" >&2; exit 5; fi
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
    [ ${#later[@]} -gt 0 ] && what+=("${later[@]}" --details "$msg")  # the card is the only place the message goes
  fi
  got=$("$hubcard" sent "$member" "${what[@]}"); rc=$?
  if [ ${#later[@]} -gt 0 ]; then
    case "$rc" in
      0) echo "CARD $got waits; the hub opens it and tells $member"; exit 0 ;;
      2|4|126|127) echo "NOT SENT $target: the hub did not record the card, and a task that waits is not typed." >&2; exit 3 ;;
    esac
  fi
  case "$rc" in
    0) msg="$msg (card $got)"; echo "CARD $got" ;;
    2|4|126|127) echo "WARNING: the hub did not record this task (no card move). Delivering anyway." >&2
       [ -n "$card" ] && msg="$msg (card $card)" ;;
    *) echo "REFUSED: the hub did not accept the card; nothing was sent." >&2; exit 5 ;;
  esac
fi
# TYPE-ONCE: only into an empty box nobody is at (hub_teams/typeonce.py looks, then one guarded command). A pane that is
# busy or being typed in is tried again for SEND_WAIT_S seconds; nothing is ever half-sent.
here="$(cd "$(dirname "$0")" && pwd)"
once="${TYPEONCE:-$here/../../hub_teams/typeonce.py}"
[ -f "$once" ] || once="$HOME/Library/Application Support/agent-infra/deploy/hub_teams/typeonce.py"
[ -f "$once" ] || { echo "NOT SENT $target: hub_teams/typeonce.py not found (set TYPEONCE)" >&2; exit 3; }
if python3 "$once" --target "$target" --wait "${SEND_WAIT_S:-600}" -- "$msg" >/dev/null; then echo "DELIVERED $target"; exit 0; fi
echo "NOT SENT $target (busy or someone is typing there; nothing was typed: send it again with --no-card)"; exit 3
