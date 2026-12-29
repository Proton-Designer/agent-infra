#!/usr/bin/env bash
# start-team.sh -- start (or resume) the lead + engineer Claude Code sessions in one tmux session,
# each with a FIXED session id so transcripts map to names (context-usage.sh, compact-agent.sh).
#
# Usage: start-team.sh <team-file>
# Team file (one session per line, # comments ok):
#   REPO=/abs/path/to/repo
#   SESSION=agent-infra               # tmux session name
#   FLAGS="--dangerously-skip-permissions"   # optional, QUOTED, extra flags for every session
#   AUTOCOMPACT_PCT=60                # Claude Code's own auto-compaction, the net under the compaction rule (+5); max 90, 0 = off
#   <window-name> <model> <session-uuid|new> [absolute path of first prompt file]
#   lead  opus    new   /abs/run/ASSIGN-lead.md
#   eng1  sonnet  new   /abs/run/ASSIGN-eng1.md
# DRY_RUN=1 prints the commands without starting tmux or writing the team file.
#
# "new" mints a UUID and starts a fresh session with --session-id; a UUID resumes it with --resume.
# Minted ids are written back into the team file so a re-run resumes instead of duplicating.
# If a prompt file is given for a NEW session, its path is sent as the first message
# ("Read <file> in full and follow it."). Never run a conversation in two places at once:
# close any other terminal running the same session id first.
# Agent Hub identity: a window listed in <REPO>/.agent-team/hierarchy.json whose member dir has mcp.json + launch.sh is started through
# that launch.sh (same session id), so it comes back as its hub agent. TEAM_IDENTITY=0 turns this off. Test: start-team.sh --self-test
set -euo pipefail
case "${1:-}" in -h|--help) sed -n '2,/^set -euo/p' "$0" | sed '$d'; exit 0 ;; esac

# the member dir for a tmux window of this repo's hub team, or nothing
member_dir() {
  [ "${TEAM_IDENTITY:-1}" != 0 ] && [ -f "$REPO/.agent-team/hierarchy.json" ] || return 0
  local id
  id=$(python3 -I -c 'import json,re,sys
for m in json.load(open(sys.argv[1]))["members"]:
    if m.get("window")==sys.argv[2] and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", m["agent_id"]): print(m["agent_id"]); break' \
    "$REPO/.agent-team/hierarchy.json" "$1" 2>/dev/null) || return 0
  local md="$REPO/.agent-team/members/$id"
  if [ -n "$id" ] && [ -f "$md/mcp.json" ] && [ -f "$md/launch.sh" ]; then printf '%s' "$md"; fi
}

if [ "${1:-}" = "--self-test" ]; then
  d=$(mktemp -d); trap 'rm -rf "$d"' EXIT
  mkdir -p "$d/.agent-team/members/hub-lead"
  echo '{"members":[{"agent_id":"hub-lead","window":"lead"},{"agent_id":"nofiles","window":"eng1"}]}' > "$d/.agent-team/hierarchy.json"
  : > "$d/.agent-team/members/hub-lead/mcp.json"; : > "$d/.agent-team/members/hub-lead/launch.sh"
  printf 'REPO=%s\nSESSION=st-selftest\nlead opus 11111111-1111-1111-1111-111111111111\neng1 sonnet new\n' "$d" > "$d/team"
  cp "$d/team" "$d/team.orig"
  out=$(DRY_RUN=1 bash "$0" "$d/team"); fail=0
  check() { if eval "$2"; then :; else echo "FAIL: $1"; fail=1; fi; }
  check "member window uses its launch.sh with the session id" 'echo "$out" | grep -q "^\[dry\] lead: .*TEAM_SESSION_ID=11111111-1111-1111-1111-111111111111 bash .*members/hub-lead/launch.sh"'
  check "member window does not start a bare claude" '! echo "$out" | grep "^\[dry\] lead:" | grep -q " claude --resume"'
  check "a window without member files starts claude as before" 'echo "$out" | grep -q "^\[dry\] eng1: .* claude --session-id .* --name eng1"'
  off=$(TEAM_IDENTITY=0 DRY_RUN=1 bash "$0" "$d/team"); help=$(bash "$0" --help)
  check "TEAM_IDENTITY=0 turns it off" 'echo "$off" | grep -q "^\[dry\] lead: .* claude --resume"'
  check "dry run leaves the team file alone" 'cmp -s "$d/team" "$d/team.orig"'
  check "--help" 'case "$help" in *"Usage: start-team.sh"*) true ;; *) false ;; esac'
  check "every window gets the native compaction net" '[ "$(echo "$out" | grep -c " CLAUDE_AUTOCOMPACT_PCT_OVERRIDE=60 ")" = 2 ]'
  printf 'AUTOCOMPACT_PCT=0\n' >> "$d/team"; none=$(DRY_RUN=1 bash "$0" "$d/team")
  check "AUTOCOMPACT_PCT=0 turns the net off" '! echo "$none" | grep -q CLAUDE_AUTOCOMPACT'
  [ $fail = 0 ] && echo "start-team self-test PASS (8 checks)"
  exit $fail
fi

TEAM="${1:?usage: start-team.sh <team-file>}"
REPO=""; SESSION=""; FLAGS=""; AUTOCOMPACT_PCT=60
while IFS= read -r line; do
  case "$line" in REPO=*|SESSION=*|FLAGS=*|AUTOCOMPACT_PCT=*|CONFIG_DIR_*=*) eval "$line" ;; esac
done < "$TEAM"
[ -n "$REPO" ] && [ -n "$SESSION" ] || { echo "team file needs REPO= and SESSION="; exit 1; }
DRY="${DRY_RUN:-}"
[[ "$AUTOCOMPACT_PCT" =~ ^[0-9]+$ ]] || AUTOCOMPACT_PCT=60
[ "$AUTOCOMPACT_PCT" -le 90 ] || AUTOCOMPACT_PCT=90
# Panes inherit the tmux SERVER's environment, not this shell's: pass each session's Claude account
# (CLAUDE_CONFIG_DIR) explicitly and drop a parent Claude session's variables.
# Per-session account: a team-file line CONFIG_DIR_<window>=/abs/config/dir (see references/accounts.md);
# otherwise the caller's CLAUDE_CONFIG_DIR, otherwise Claude Code's default (~/.claude).
BASE_ENV="env -u CLAUDECODE -u CLAUDE_CODE_SESSION_ID -u CLAUDE_PID -u CLAUDE_CODE_MESSAGING_SOCKET -u CLAUDE_CODE_MESSAGING_TOKEN -u CLAUDE_CODE_CHILD_SESSION -u CLAUDE_CODE_ENTRYPOINT"
if [ -z "$DRY" ] && tmux has-session -t "$SESSION" 2>/dev/null; then echo "tmux session '$SESSION' exists: tmux attach -t $SESSION"; exit 0; fi

first=1; tmp="$TEAM.tmp.$$"; : > "$tmp"
while IFS= read -r line; do
  case "$line" in ''|\#*|REPO=*|SESSION=*|FLAGS=*|AUTOCOMPACT_PCT=*|CONFIG_DIR_*=*) printf '%s\n' "$line" >> "$tmp"; continue ;; esac
  read -r win model sid prompt <<< "$line"
  cfgvar="CONFIG_DIR_$win"; cfg="${!cfgvar:-${CLAUDE_CONFIG_DIR:-}}"
  CLEAN_ENV="$BASE_ENV${cfg:+ CLAUDE_CONFIG_DIR=$cfg}"
  [ "$AUTOCOMPACT_PCT" -gt 0 ] && CLEAN_ENV="$CLEAN_ENV CLAUDE_AUTOCOMPACT_PCT_OVERRIDE=$AUTOCOMPACT_PCT"   # a member's own launch.sh may raise or lower it
  mode=resume
  if [ "$sid" = new ]; then sid=$(uuidgen | tr 'A-Z' 'a-z'); mode=new; fi
  printf '%s %s %s %s\n' "$win" "$model" "$sid" "${prompt:-}" >> "$tmp"
  md=$(member_dir "$win")
  if [ -n "$md" ]; then  # the launcher's script sets model, permissions and identity itself
    newenv=""; [ $mode = new ] && newenv=" TEAM_NEW_SESSION=1"
    cmd="$CLEAN_ENV TEAM_SESSION_ID=$sid$newenv bash $(printf '%q' "$md/launch.sh")"
  elif [ $mode = new ]; then cmd="$CLEAN_ENV claude --session-id $sid --model $model --name $win $FLAGS"
  else cmd="$CLEAN_ENV claude --resume $sid --model $model $FLAGS"; fi
  if [ -n "$DRY" ]; then echo "[dry] $win: $cmd${prompt:+  → first msg: Read $prompt in full and follow it.}"; continue; fi
  if [ $first = 1 ]; then tmux new-session -d -s "$SESSION" -n "$win" -x 220 -y 60 -c "$REPO" "$cmd"; first=0
  else tmux new-window -t "$SESSION" -n "$win" -c "$REPO" "$cmd"; fi
  echo "$win  $model  $sid  ($mode)"
  if [ $mode = new ] && [ -n "${prompt:-}" ]; then
    # wait until the Claude TUI shows its input prompt (8s was too short in practice)
    ( for _ in $(seq 1 60); do tmux capture-pane -p -t "$SESSION:$win" | grep -q "bypass permissions\|? for shortcuts" && break; sleep 2; done; sleep 3
      once="${TYPEONCE:-$HOME/Library/Application Support/agent-infra/deploy/hub_teams/typeonce.py}"
      python3 "$once" --target "$SESSION:$win" --wait 300 -- "Read $prompt in full and follow it." >/dev/null ) &
  fi
done < "$TEAM"
if [ -n "$DRY" ]; then rm -f "$tmp"; exit 0; fi
mv "$tmp" "$TEAM"
tmux set-option -t "$SESSION" -g history-limit 20000
tmux set-option -t "$SESSION" -g mouse on
tmux set-option -t "$SESSION" -g focus-events on
tmux select-window -t "$SESSION:$(awk '!/^(#|REPO=|SESSION=|FLAGS=|AUTOCOMPACT_PCT=|$)/{print $1; exit}' "$TEAM")"
echo "Started. Attach: tmux attach -t $SESSION   (windows: Ctrl-b <n>, detach: Ctrl-b d)"
wait
