#!/usr/bin/env bash
# The Brain librarian: an always-on Sonnet Claude Code session (Opus until 2026-11-23) in tmux, running as the fixed hub identity `librarian` (TASK-097).
#   scripts/librarian.sh start      start the tmux session (no-op if it is already running)
#   scripts/librarian.sh stop       end the tmux session (Claude exits; its hub presence goes away)
#   scripts/librarian.sh status     running or not (exit 0 / 1), conversation, Keychain token
#   scripts/librarian.sh ensure     start it only when it is not running (quiet when it is); what the watchdog calls
#   scripts/librarian.sh compact    one step of the managed compaction (TASK-168; `ensure` runs it every tick): at >= LIBRARIAN_COMPACT_PCT (55) context,
#                                   when idle: checkpoint to the Drive state note, /compact, re-read CLAUDE.md + the state note. 0 = off
#   scripts/librarian.sh watch      forever: ensure, sleep LIBRARIAN_INTERVAL (60 s); the LaunchAgent runs this
# AGENT-HOMES: with Ayman's approval (scripts/claude_account.py approve-agents) the folder is trusted before each start, in the
# config of the account it runs under. It never asks for a browser (--no-chrome). A session stopped at a startup question is named
# by `status` and listed by the hub.
# The session runs in ~/.agent-infra/librarian (instructions installed there by integrations/launchd/install-librarian.sh, OUTSIDE
# the repo so the build CLAUDE.md does not load). tmux starts claude WITHOUT a shell, so ~/.zshenv is not read: PATH (with ~/.local/bin),
# HOME, USER, HUB_URL, HUB_MACHINE, HUB_REPO and the fixed identity (HUB_FIXED_AGENT / HUB_FIXED_TOKEN_ITEM, read by the agent-hub
# plugin's SessionStart hook) are passed explicitly. CLAUDE_CONFIG_DIR is not set for ~/.claude (setting it there loses the Keychain
# login); it is set only when scripts/claude_account.py moved the librarian to another folder. A previous
# conversation in that folder is continued (--continue); the first start gets a short brief. No token is ever on a command line.
# Env overrides (tests): TMUX_BIN, CLAUDE_BIN, SECURITY, LIBRARIAN_DIR, LIBRARIAN_SESSION, LIBRARIAN_MODEL, LIBRARIAN_INTERVAL, LIBRARIAN_MAX_LOOPS,
#   LIBRARIAN_COMPACT_PCT, LIBRARIAN_COMPACT_CMD (tests), CLAUDE_PROJECTS_DIR, CLAUDE_ACCOUNTS_FILE, HUB_URL, HUB_MACHINE, RESOLVER_SHELL, RESOLVE_DIRS.
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
SESSION="${LIBRARIAN_SESSION:-librarian}"
DIR="${LIBRARIAN_DIR:-$HOME/.agent-infra/librarian}"
MACHINE="${HUB_MACHINE:-mini}"
URL="${HUB_URL:-http://127.0.0.1:8700}"
ITEM="agent-hub-librarian"
MODEL="${LIBRARIAN_MODEL:-sonnet}"
SECURITY="${SECURITY:-security}"
BRIEF="You are the Brain librarian. Read CLAUDE.md in this folder and follow its startup checklist."

die() { echo "librarian.sh: $*" >&2; exit "${2:-1}"; }

# TWO-ACCOUNTS: the config folder of this service, if it was moved off ~/.claude (hub_teams/accounts.py reads the same file)
ACCOUNTS="${CLAUDE_ACCOUNTS_FILE:-$HOME/.agent-infra/claude-accounts}"
CFG="$(sed -n 's/^librarian=//p' "$ACCOUNTS" 2>/dev/null | head -1 || true)"  # no file = the default
LOGIN_ITEM="Claude Code-credentials"
if [ -n "$CFG" ]; then
  [[ "$CFG" =~ ^/[A-Za-z0-9._/@+-]+$ ]] && [ -d "$CFG" ] || die "$ACCOUNTS names a folder for the librarian that is not there: $CFG" 2
  # Claude Code names a folder's own Keychain item after a hash of the folder
  LOGIN_ITEM="$LOGIN_ITEM-$(printf '%s' "$CFG" | shasum -a 256 | cut -c1-8)"
  export CLAUDE_PROJECTS_DIR="${CLAUDE_PROJECTS_DIR:-$CFG/projects}"
fi
[[ "$SESSION" =~ ^[A-Za-z0-9_-]{1,40}$ ]] || die "LIBRARIAN_SESSION must be a plain tmux session name" 2
[[ "$MODEL" =~ ^[A-Za-z0-9._:-]{1,60}$ ]] || die "LIBRARIAN_MODEL has characters that are not allowed" 2
[[ "$MACHINE" =~ ^[a-z0-9][a-z0-9-]{0,31}$ ]] || die "HUB_MACHINE must look like 'mini'" 2
[[ "$URL" =~ ^https?://[A-Za-z0-9._:/-]+$ ]] || die "HUB_URL has characters that are not allowed" 2
case "$DIR" in /*) ;; *) die "LIBRARIAN_DIR must be an absolute path" 2 ;; esac
[[ "$DIR" =~ ^/[A-Za-z0-9._/@+-]+$ ]] || die "LIBRARIAN_DIR has characters that are not allowed" 2
# shellcheck source=../integrations/launchd/resolve-bin.sh
. "$REPO/integrations/launchd/resolve-bin.sh"
# shellcheck source=../integrations/launchd/lib.sh
. "$REPO/integrations/launchd/lib.sh"

# NOT named TMUX: tmux itself reads $TMUX (its socket path) from the environment, so assigning it made every tmux call fail when this
# script ran from inside a tmux pane (status/stop reported "NOT running" for a running session)
tmx() { "$TMUX_CMD" "$@"; }
resolve() { # resolve the binaries lazily: `status`/`stop` need only tmux
  TMUX_CMD="$(resolve_bin tmux)" || die "tmux not found (brew install tmux)"
  if [ "${1:-}" = claude ]; then CLAUDE="$(resolve_bin claude)" || die "claude not found in your login shell's PATH or ~/.local/bin"; fi
}
running() { tmx has-session -t "=$SESSION" >/dev/null 2>&1; } # `=` = exact name: a bare name prefix-matches other sessions
has_token() { "$SECURITY" find-generic-password -a "$MACHINE" -s "$ITEM" >/dev/null 2>&1; }
has_conversation() { # Claude keeps conversations in ~/.claude/projects/<path with every non-alphanumeric as ->/*.jsonl
  local enc; enc="$(printf '%s' "$DIR" | sed 's/[^A-Za-z0-9]/-/g')"
  compgen -G "${CLAUDE_PROJECTS_DIR:-$HOME/.claude/projects}/$enc/*.jsonl" >/dev/null 2>&1
}

# LIBRARIAN-LOGIN: a session that hit a login error stays at it: a running claude keeps the login it started with, and --continue shows the
# old error again as if it were new (nothing runs a turn). True (0) = the conversation's last turn is Claude Code's authentication error
# and the Keychain login was replaced AFTER it, so a fresh conversation will work. A login nobody replaced is left alone: no restart loop.
# Only the item's modification date is read, never the secret.
login_replaced() {
  local enc mdat; enc="$(printf '%s' "$DIR" | sed 's/[^A-Za-z0-9]/-/g')"
  mdat="$("$SECURITY" find-generic-password -s "$LOGIN_ITEM" 2>/dev/null | sed -n 's/.*"mdat".*"\([0-9]\{14\}\)Z.*/\1/p')" || return 1
  [ -n "$mdat" ] || return 1
  python3 -I -B - "${CLAUDE_PROJECTS_DIR:-$HOME/.claude/projects}/$enc" "$mdat" "$STAMP" <<'PY'
import glob, json, os, sys
from datetime import datetime, timezone  # /usr/bin/python3 is 3.9: no datetime.UTC

folder, mdat, stamp = sys.argv[1:]
try:
    newest = max(glob.glob(os.path.join(folder, "*.jsonl")), key=os.path.getmtime)
    last = None
    with open(newest, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("type") in ("user", "assistant") and not row.get("isSidechain"):
                last = row
    if not last or last.get("error") != "authentication_failed" or not last.get("isApiErrorMessage"):
        sys.exit(1)
    at = datetime.fromisoformat(str(last["timestamp"]).replace("Z", "+00:00"))
    new_login = datetime.strptime(mdat, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
    started = open(stamp).read().strip() if os.path.exists(stamp) else ""
    if started.isdigit() and at.timestamp() < int(started):
        sys.exit(1)  # an error of a conversation that has already been replaced
    sys.exit(0 if new_login > at else 1)
except (OSError, KeyError, ValueError):
    sys.exit(1)
PY
}

# A FRESH conversation once a day (TASK-097): the Drive state note carries everything, so a conversation that lives for days only
# accumulates drift. The stamp file records when the current conversation was started; it is stale when it is older than 24 h or older
# than the most recent LIBRARIAN_FRESH_HOUR (default 04) o'clock local. A stale one is replaced at the next ensure (the running session
# is ended and a new one started); a crash restart within the same day uses --continue. LIBRARIAN_NOW (epoch) is for tests.
STAMP="$DIR/.conversation-started"
FRESH_HOUR="${LIBRARIAN_FRESH_HOUR:-04}"
[[ "$FRESH_HOUR" =~ ^[0-9]{1,2}$ ]] || die "LIBRARIAN_FRESH_HOUR must be an hour 0-23" 2
now_s() { echo "${LIBRARIAN_NOW:-$(date +%s)}"; }
stamp_stale() { # 0 = stale, 1 = fine, 2 = no stamp
  local st now boundary; [ -f "$STAMP" ] || return 2
  st="$(cat "$STAMP" 2>/dev/null)"; [[ "$st" =~ ^[0-9]+$ ]] || return 0
  now="$(now_s)"
  boundary="$(epoch_today_at "$now" "${FRESH_HOUR#0}")"; [ "$boundary" -le "$now" ] || boundary=$((boundary - 86400))
  { [ "$st" -lt "$boundary" ] || [ $((now - st)) -ge 86400 ]; } && return 0
  return 1
}
mark_fresh() { now_s > "$STAMP"; }

# Managed compaction (TASK-168): the python state machine in hub_teams/librarian_compact.py, one step per call; never fails the watchdog.
compact_step() {
  local uv; uv="$(resolve_bin uv 2>/dev/null)" || uv=""
  if [ -n "${LIBRARIAN_COMPACT_CMD:-}" ]; then
    LIBRARIAN_DIR="$DIR" LIBRARIAN_SESSION="$SESSION" TMUX_BIN="$TMUX_CMD" bash -c "$LIBRARIAN_COMPACT_CMD" || true
  elif [ -n "$uv" ]; then
    LIBRARIAN_DIR="$DIR" LIBRARIAN_SESSION="$SESSION" TMUX_BIN="$TMUX_CMD" LIBRARIAN_COMPACT_PCT="${LIBRARIAN_COMPACT_PCT:-55}" \
      "$uv" run --quiet --no-sync --project "$REPO" python -m hub_teams.librarian_compact || true
  fi
}

# AGENT-HOMES (hub_teams/agent_homes.py): nothing here answers a question, it only trusts the approved home and names what is stuck
homes() { PYTHONPATH="$REPO" "$REPO/.venv/bin/python" -B -m hub_teams.agent_homes "$@"; }
stuck() { tmx capture-pane -p -t "=$SESSION:" 2>/dev/null | homes look "$DIR" 2>/dev/null || true; }

start() {
  resolve claude
  if running; then echo "librarian: already running (tmux session $SESSION)"; return 0; fi
  [ -f "$DIR/CLAUDE.md" ] || die "no instructions in $DIR: run integrations/launchd/install-librarian.sh first"
  local user path; user="${USER:-$(id -un)}"
  path="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
  for b in "$CLAUDE" "$TMUX_CMD"; do case ":$path:" in *":$(dirname "$b"):"*) ;; *) path="$path:$(dirname "$b")" ;; esac; done
  local envs=("PATH=$path" "HOME=$HOME" "USER=$user" "LOGNAME=$user" "HUB_URL=$URL" "HUB_MACHINE=$MACHINE" "HUB_REPO=$REPO"
              "HUB_FIXED_AGENT=librarian" "HUB_FIXED_TOKEN_ITEM=$ITEM")
  [ -z "$CFG" ] || envs+=("CLAUDE_CONFIG_DIR=$CFG")
  rm -f "$DIR/.startup-question"
  if [ -f "$HOME/.agent-infra/agents-approved" ]; then
    local t=0; homes trust librarian "$DIR" "${CFG:-$HOME}/.claude.json" || t=$?
    [ "$t" != 3 ] || { echo "librarian: Claude's config is busy: starting at the next check"; return 0; }
  fi
  # CHANNEL-PLUGIN: the librarian is a plain (non-strict) session with the agent-hub plugin: where the managed settings file allows it, its hub
  # messages arrive as the allowlisted channel (no development flag, no dialog); elsewhere it stays as it was (doorbell and hooks)
  local chan=()
  local flags=(--no-chrome)  # it needs no browser; a new account would otherwise ask at every start
  if python3 -B "$REPO/scripts/managed_channel_ok.py" >/dev/null 2>&1; then chan=(--channels plugin:agent-hub@agent-infra); envs+=("HUB_CHANNEL_PUSH=1"); fi
  local rc=0; stamp_stale || rc=$?  # 0 stale, 1 fine, 2 no stamp (an older install: continue, do not guess)
  if has_conversation && [ "$rc" != 0 ] && ! login_replaced; then
    [ "$rc" = 2 ] && mark_fresh
    tmx new-session -d -s "$SESSION" -c "$DIR" -x 200 -y 50 env "${envs[@]}" "$CLAUDE" "${flags[@]}" ${chan[@]+"${chan[@]}"} --model "$MODEL" --continue \
      || { running && { echo "librarian: already running (started meanwhile)"; return 0; }; die "tmux could not start the session"; }
    echo "librarian: started (continuing the previous conversation)"
  else
    # `--` before the positional prompt: flags such as --allowedTools are variadic
    tmx new-session -d -s "$SESSION" -c "$DIR" -x 200 -y 50 env "${envs[@]}" "$CLAUDE" "${flags[@]}" ${chan[@]+"${chan[@]}"} --model "$MODEL" -- "$BRIEF" \
      || { running && { echo "librarian: already running (started meanwhile)"; return 0; }; die "tmux could not start the session"; }
    mark_fresh
    echo "librarian: started (new conversation)"
  fi
}

case "${1:-}" in
  start) start ;;
  ensure)
    resolve claude
    if running && login_replaced; then
      echo "librarian: it stopped at a login error and the login was replaced since: ending it for a fresh conversation"
      tmx kill-session -t "=$SESSION"
    fi
    if running; then
      stamp_stale && rc=0 || rc=$?
      case "$rc" in
        2) mark_fresh; compact_step; exit 0 ;;  # a session that predates the stamp: adopt it as of now
        0) echo "librarian: the conversation is from before the daily refresh: ending it for a fresh one"
           tmx kill-session -t "=$SESSION" ;;
        *) q="$(stuck)"; [ -z "$q" ] || { echo "librarian: stopped at a startup question ($q)"; exit 0; }
           compact_step; exit 0 ;;
      esac
    fi
    start ;;
  compact) resolve; running && compact_step || echo "librarian: not running" ;;
  stop)
    resolve
    rm -f "$DIR/.startup-question"
    if running; then tmx kill-session -t "=$SESSION"; echo "librarian: stopped"; else echo "librarian: not running"; fi ;;
  status)
    resolve
    tok="missing (Keychain item $ITEM / $MACHINE)"; has_token && tok="present"
    conv="none yet"; has_conversation && conv="yes (will --continue)"
    stamp_stale && conv="stale (a fresh one starts at the next ensure)"
    if running; then
      q="$(stuck)"
      [ -z "$q" ] || { echo "librarian: stopped at a startup question ($q): tmux attach -t $SESSION"; exit 1; }
      echo "librarian: running (tmux session $SESSION); conversation: $conv; token: $tok"
    else echo "librarian: NOT running; conversation: $conv; token: $tok"; exit 1; fi ;;
  watch)
    n=0
    trap 'exit 0' TERM INT
    # phase 4: the keeper reads it (ops/beats.py). No python, no sign, and then nothing is judged
    sign() { python3 -I -S "$(dirname "$0")/../ops/beats.py" librarian ensure --pid "$$" "$@" >/dev/null 2>&1 || true; }
    sign --start
    while :; do
      # at most 5 minutes: a tmux or Keychain that never answers must not be waited for for ever
      "$0" ensure & ensure=$!
      ( exec >/dev/null 2>&1; sleep "${LIBRARIAN_ENSURE_S:-300}" & nap=$!; trap 'kill "$nap"; exit 0' TERM
        wait "$nap"; kill -TERM "$ensure" ) & late=$!
      wait "$ensure" || echo "librarian.sh: ensure failed ($(date '+%H:%M:%S')); will retry" >&2
      kill "$late" 2>/dev/null; wait "$late" 2>/dev/null
      sign
      n=$((n + 1)); [ -n "${LIBRARIAN_MAX_LOOPS:-}" ] && [ "$n" -ge "$LIBRARIAN_MAX_LOOPS" ] && exit 0
      sleep "${LIBRARIAN_INTERVAL:-60}" & wait $!
    done ;;
  *) sed -n '2,8p' "$0"; exit 2 ;;
esac
