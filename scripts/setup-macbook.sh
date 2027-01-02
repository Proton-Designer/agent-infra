#!/usr/bin/env bash
# One-shot setup of the Agent Hub client side ON THE MACBOOK. Idempotent; no secrets in the repo.
#   scripts/setup-macbook.sh [--dry-run] [--skip-node] [--teams]
# --teams also installs the team-supervisor LaunchAgent, so agent teams can be made on, stopped on and resumed on this Mac (own scoped
#   token, same hidden prompt; it runs only while the Mac is awake: no caffeinate, no wake timers).
# --dry-run prints what would change and changes nothing (no Keychain, no files, no installs).
# Tokens are created by Ayman on the Mini (the script prints the exact commands) and pasted at a hidden prompt. Each one is
# checked against the hub BEFORE it is stored, and reaches the Keychain through `security -i` on stdin, so it is never on a
# command line (ps) and never printed. Env overrides (tests): MINI_HOST, HUB_MACHINE, ZSHENV_FILE.
set -euo pipefail

MINI_HOST="${MINI_HOST:-mini.tail497910.ts.net}"
HUB_URL="https://${MINI_HOST}:8443"
BRAIN_URL="${HUB_URL}/brain/mcp"
MACHINE="${HUB_MACHINE:-macbook}"
REPO="$(cd "$(dirname "$0")/.." && pwd)"
ZSHENV="${ZSHENV_FILE:-$HOME/.zshenv}"
SCOPES_LAUNCHER="agents:spawn,hub:read,hub:send,hub:rooms,hub:tasks,brain:read,brain:read_content"
DRY=0 SKIP_NODE=0 TEAMS=0
for a in "$@"; do
  case "$a" in
    --dry-run) DRY=1 ;;
    --skip-node) SKIP_NODE=1 ;;
    --teams) TEAMS=1 ;;
    -h|--help) sed -n '2,11p' "$0"; exit 0 ;;
    *) echo "unknown option: $a" >&2; exit 2 ;;
  esac
done
[[ "$MACHINE" =~ ^[a-z0-9][a-z0-9-]{0,31}$ ]] || { echo "HUB_MACHINE must look like 'macbook'" >&2; exit 2; }
[[ "$MINI_HOST" =~ ^[A-Za-z0-9.-]+$ ]] || { echo "MINI_HOST has characters that are not allowed" >&2; exit 2; }

say() { echo "==> $*"; }
act() { # act "description" cmd...   (runs only when not --dry-run)
  local d="$1"; shift
  if [ "$DRY" = 1 ]; then echo "[dry-run] $d"; else echo "$d"; "$@"; fi
}
have_key() { security find-generic-password -a "${2:-$MACHINE}" -s "$1" >/dev/null 2>&1; }  # have_key service [account]

# HTTP status of GET /v1/agents (read-only, needs hub:read: both tokens have it) with the token as a bearer. The header goes to
# curl on stdin (`-K -`), not argv, so the token is not visible in `ps`. Prints 000 when the hub cannot be reached.
hub_status_with() { # token
  printf 'header = "Authorization: Bearer %s"\n' "$1" | curl -sS -o /dev/null -m 8 -K - -w '%{http_code}' "$HUB_URL/v1/agents" 2>/dev/null || true
}

# Keychain item with a hidden paste prompt; never echoes or logs the token.
ensure_token() { # service  create-command-for-the-Mini  [keychain account, default the machine name]
  local svc="$1" cmd="$2" acct="${3:-$MACHINE}" tok=""
  if have_key "$svc" "$acct"; then echo "ok      Keychain $svc/$acct already set"; return 0; fi
  echo
  echo "Keychain item '$svc' (account '$acct') is missing. On the MINI (ssh aymanmohammed@$MINI_HOST) run:"
  echo "    $cmd"
  echo "It prints a token ONCE."
  if [ "$DRY" = 1 ]; then echo "[dry-run] would prompt for the token and store it"; return 0; fi
  [ -t 0 ] || { echo "no terminal to prompt on; rerun interactively" >&2; return 1; }
  read -r -s -p "Paste the token (hidden), Enter to skip: " tok; echo
  if [ -z "$tok" ]; then echo "skipped $svc (rerun later)"; return 0; fi
  [[ "$tok" =~ ^[A-Za-z0-9._~+/=-]{16,}$ ]] || { echo "that does not look like a hub token" >&2; return 1; }
  local code; code="$(hub_status_with "$tok")"
  case "$code" in
    200) ;;
    401|403) echo "the hub REJECTED that token (HTTP $code): nothing stored. Was it created on the Mini for this hub ($HUB_URL) with the command above? Create a new one and rerun." >&2; return 1 ;;
    *) echo "could not check the token against $HUB_URL (HTTP ${code:-none}): nothing stored. Is the Mini awake? Rerun." >&2; return 1 ;;
  esac
  # `security -i` reads the command from stdin: the token is not an argument of any process (the regex above rules out quoting tricks)
  printf 'add-generic-password -U -a %s -s %s -w %s\n' "$acct" "$svc" "$tok" | security -i >/dev/null 2>&1 \
    || { echo "could not store the token in the Keychain (security -i failed): is the login keychain unlocked?" >&2; unset tok; return 1; }
  unset tok
  have_key "$svc" "$acct" || { echo "the Keychain does not show $svc/$acct after storing it" >&2; return 1; }
  echo "stored  Keychain $svc/$acct (checked against the hub: accepted)"
}

# 1. Tailscale up and the Mini reachable on 8443
say "1/6 Tailscale"
TS="$(command -v tailscale || true)"
[ -n "$TS" ] || TS=/Applications/Tailscale.app/Contents/MacOS/Tailscale
if [ ! -x "$TS" ]; then echo "FAIL: Tailscale not found. Install it and sign in, then rerun." >&2; exit 1; fi
if ! "$TS" status >/dev/null 2>&1; then echo "FAIL: Tailscale is not up (open the app, connect), then rerun." >&2; exit 1; fi
echo "ok      Tailscale is up"
command -v uv >/dev/null 2>&1 || echo "warn    uv not found: scripts/outside-test.sh needs it (brew install uv)"
code="$(curl -sS -o /dev/null -m 8 -w '%{http_code}' "$HUB_URL/healthz" 2>/dev/null || true)"
if [ "$code" = "200" ]; then echo "ok      $HUB_URL/healthz -> 200"
else echo "FAIL: $HUB_URL/healthz answered '${code:-no reply}' (is the Mini awake and tailscale-expose.sh applied?)" >&2; exit 1; fi

# 2. Tokens
say "2/6 Keychain tokens"
ensure_token agent-hub-launcher "scripts/prod.sh hub agent create launcher-$MACHINE --kind sdk_worker --machine $MACHINE --scopes $SCOPES_LAUNCHER"
if [ "$SKIP_NODE" = 0 ]; then
  ensure_token agent-hub-node "scripts/prod.sh hub agent create node-$MACHINE --kind sdk_worker --machine $MACHINE --scopes hub:read"
fi

# 3. Shell env
say "3/6 $ZSHENV"
setenv() { # NAME VALUE
  local n="$1" v="$2" line
  line="export $n=\"$v\""
  if [ -f "$ZSHENV" ] && grep -qxF "$line" "$ZSHENV"; then echo "ok      $n already set"; return 0; fi
  if [ "$DRY" = 1 ]; then echo "[dry-run] would set $line in $ZSHENV"; return 0; fi
  touch "$ZSHENV"
  if grep -q "^export $n=" "$ZSHENV"; then
    local tmp; tmp="$(mktemp)"; grep -v "^export $n=" "$ZSHENV" >"$tmp"; cat "$tmp" >"$ZSHENV"; rm -f "$tmp"
  fi
  echo "$line" >>"$ZSHENV"; echo "set     $n"
}
setenv HUB_URL "$HUB_URL"
setenv HUB_MACHINE "$MACHINE"
setenv HUB_REPO "$REPO"

# 4. Plugin
say "4/6 Claude Code plugin agent-hub"
if ! command -v claude >/dev/null 2>&1; then echo "FAIL: claude CLI not found" >&2; exit 1; fi
# capture first: `cmd | grep -q` under pipefail reports cmd's SIGPIPE as "not found" when grep quits early
markets="$(claude plugin marketplace list 2>/dev/null || true)"; plugins="$(claude plugin list 2>/dev/null || true)"
if grep -q agent-infra <<<"$markets"; then echo "ok      marketplace agent-infra"
else act "add marketplace $REPO/integrations/claude-code" claude plugin marketplace add "$REPO/integrations/claude-code"; fi
if grep -q 'agent-hub@agent-infra' <<<"$plugins"; then echo "ok      plugin agent-hub installed"
else act "install agent-hub@agent-infra" claude plugin install agent-hub@agent-infra; fi
# CHANNEL-PLUGIN: the plugin is a Claude Code channel (hub messages pushed into the session, no development flag, no dialog) only when
# the managed settings file allows it. It needs root: this script never runs sudo, it prints the one command for the owner.
if why="$(python3 -B "$REPO/scripts/managed_channel_ok.py")"; then echo "ok      managed settings allow the agent-hub channel"
else
  echo "NEEDS YOU: the agent-hub channel is not allowed on this Mac ($why). Run once:"
  echo "  sudo bash $REPO/integrations/claude-code/install-managed-settings.sh"
  echo "Then start sessions with: HUB_CHANNEL_PUSH=1 claude --channels plugin:agent-hub@agent-infra  (or scripts/claude-hub)"
fi

# 5. hub-node LaunchAgent
say "5/6 hub-node LaunchAgent"
if [ "$SKIP_NODE" = 1 ]; then echo "skipped (--skip-node)"
elif ! have_key agent-hub-node; then
  # without its token the node exits 2 at once and launchd would respawn it forever (KeepAlive)
  echo "skipped: no Keychain item agent-hub-node yet. Create the node token on the Mini (step 2 shows the command), then rerun this script."
else
  # the node's LaunchAgent PATH is minimal: the installer writes the ABSOLUTE paths of claude/tmux/uv into the plist (TASK-067)
  . "$REPO/integrations/launchd/resolve-bin.sh"
  if c="$(resolve_bin claude)"; then echo "ok      claude -> $c (written into the hub-node plist)"
  else echo "FAIL: claude not found in your login shell's PATH or ~/.local/bin: install Claude Code first (the node cannot resume sessions without it)." >&2; exit 1; fi
  if [ "$DRY" = 1 ]; then echo "[dry-run] would run integrations/launchd/install-hub-node.sh $MACHINE $HUB_URL"
  else "$REPO/integrations/launchd/install-hub-node.sh" "$MACHINE" "$HUB_URL"; fi
fi

# 6. brain-mcp in Claude Code (token comes from the Keychain; Claude stores the header in ~/.claude.json, 0600, your user only)
say "6/6 brain-mcp"
if claude mcp get brain >/dev/null 2>&1; then echo "ok      brain MCP already registered"
elif [ "$DRY" = 1 ]; then echo "[dry-run] would run: claude mcp add --transport http --scope user brain $BRAIN_URL --header 'Authorization: Bearer <Keychain agent-hub-launcher>'"
elif have_key agent-hub-launcher; then
  tok="$(security find-generic-password -a "$MACHINE" -s agent-hub-launcher -w)"
  claude mcp add --transport http --scope user brain "$BRAIN_URL" --header "Authorization: Bearer $tok" >/dev/null
  unset tok; echo "added   brain -> $BRAIN_URL"
else echo "skipped brain (no launcher token yet; rerun after step 2)"; fi

# 7. team-supervisor LaunchAgent (opt-in): teams on this Mac, stop and resume. Its token is its own identity, bound to THIS machine on the hub.
if [ "$TEAMS" = 1 ]; then
  say "teams: team-supervisor LaunchAgent"
  command -v tmux >/dev/null 2>&1 || { echo "FAIL: tmux not found (brew install tmux): teams run in tmux sessions." >&2; exit 1; }
  ensure_token agent-hub-team "scripts/prod.sh hub agent create team-provisioner-$MACHINE --kind claude_code --tier local --machine $MACHINE --scopes hub:read,hub:send,hub:teams,hub:directives,hub:provision" team-provisioner
  if ! have_key agent-hub-team team-provisioner; then
    echo "skipped: no team-supervisor token yet. Create it on the Mini (the command is above), then rerun with --teams."
  elif [ "$DRY" = 1 ]; then echo "[dry-run] would run integrations/launchd/install-team-supervisor.sh $MACHINE $HUB_URL"
  else "$REPO/integrations/launchd/install-team-supervisor.sh" "$MACHINE" "$HUB_URL"; fi

  # item 24: what teams, tests and test browsers leave behind. Practice until somebody has read its list; a mode that is there stays
  say "teams: clean-up every 30 minutes"
  SWEEP="$HOME/Library/LaunchAgents/com.agent-infra.disk-sweep-leaks.plist"
  if [ -f "$SWEEP" ] && grep -q '<string>--run</string>' "$SWEEP"; then echo "ok      it cleans for real"
  elif [ "$DRY" = 1 ]; then echo "[dry-run] would run integrations/launchd/install-disk-sweep.sh --leaks --practice"
  else
    UV="${UV_BIN:-}" "$REPO/integrations/launchd/install-disk-sweep.sh" --leaks --practice
    echo "  what it would remove: ~/Library/Logs/agent-infra/disk-sweep-leaks.log"
    echo "  to let it clean for real: integrations/launchd/install-disk-sweep.sh --leaks"
  fi
fi

say "transcript retention"
if [ "$DRY" = 1 ]; then "$REPO/scripts/claude-retention.sh" --dry-run; else "$REPO/scripts/claude-retention.sh"; fi
say "permission allow list"
# a dry run changes nothing: without this Apple's python3 writes its bytecode cache under HOME
if [ "$DRY" = 1 ]; then PYTHONDONTWRITEBYTECODE=1 python3 "$REPO/scripts/permission_allowlist.py" --install --dry-run; else python3 "$REPO/scripts/permission_allowlist.py" --install; fi

echo
echo "Done. Open a NEW terminal (so ~/.zshenv applies), run 'claude', then follow docs/runbooks/macbook.md."
