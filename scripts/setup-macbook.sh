#!/usr/bin/env bash
# One-shot setup of the Agent Hub client side ON THE MACBOOK. Idempotent; no secrets in the repo.
#   scripts/setup-macbook.sh [--dry-run] [--skip-node]
# --dry-run prints what would change and changes nothing (no Keychain, no files, no installs).
# Tokens are created by Ayman on the Mini (the script prints the exact commands) and pasted at a hidden prompt.
set -euo pipefail

MINI_HOST="${MINI_HOST:-mini.tail497910.ts.net}"
HUB_URL="https://${MINI_HOST}:8443"
BRAIN_URL="${HUB_URL}/brain/mcp"
MACHINE="${HUB_MACHINE:-macbook}"
REPO="$(cd "$(dirname "$0")/.." && pwd)"
ZSHENV="${ZSHENV_FILE:-$HOME/.zshenv}"
SCOPES_LAUNCHER="agents:spawn,hub:read,hub:send,hub:rooms,hub:tasks,brain:read,brain:read_content"
DRY=0 SKIP_NODE=0
for a in "$@"; do
  case "$a" in
    --dry-run) DRY=1 ;;
    --skip-node) SKIP_NODE=1 ;;
    -h|--help) sed -n '2,5p' "$0"; exit 0 ;;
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
have_key() { security find-generic-password -a "$MACHINE" -s "$1" >/dev/null 2>&1; }

# Keychain item with a hidden paste prompt; never echoes or logs the token.
ensure_token() { # service  create-command-for-the-Mini
  local svc="$1" cmd="$2" tok=""
  if have_key "$svc"; then echo "ok      Keychain $svc/$MACHINE already set"; return 0; fi
  echo
  echo "Keychain item '$svc' (account '$MACHINE') is missing. On the MINI (ssh aymanmohammed@$MINI_HOST) run:"
  echo "    $cmd"
  echo "It prints a token ONCE."
  if [ "$DRY" = 1 ]; then echo "[dry-run] would prompt for the token and store it"; return 0; fi
  [ -t 0 ] || { echo "no terminal to prompt on; rerun interactively" >&2; return 1; }
  read -r -s -p "Paste the token (hidden), Enter to skip: " tok; echo
  if [ -z "$tok" ]; then echo "skipped $svc (rerun later)"; return 0; fi
  [[ "$tok" =~ ^[A-Za-z0-9._~+/=-]{16,}$ ]] || { echo "that does not look like a hub token" >&2; return 1; }
  security add-generic-password -U -a "$MACHINE" -s "$svc" -w "$tok" >/dev/null
  echo "stored  Keychain $svc/$MACHINE"
}

# 1. Tailscale up and the Mini reachable on 8443
say "1/6 Tailscale"
TS="$(command -v tailscale || true)"
[ -n "$TS" ] || TS=/Applications/Tailscale.app/Contents/MacOS/Tailscale
if [ ! -x "$TS" ]; then echo "FAIL: Tailscale not found. Install it and sign in, then rerun." >&2; exit 1; fi
if ! "$TS" status >/dev/null 2>&1; then echo "FAIL: Tailscale is not up (open the app, connect), then rerun." >&2; exit 1; fi
echo "ok      Tailscale is up"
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
if claude plugin marketplace list 2>/dev/null | grep -q agent-infra; then echo "ok      marketplace agent-infra"
else act "add marketplace $REPO/integrations/claude-code" claude plugin marketplace add "$REPO/integrations/claude-code"; fi
if claude plugin list 2>/dev/null | grep -q 'agent-hub@agent-infra'; then echo "ok      plugin agent-hub installed"
else act "install agent-hub@agent-infra" claude plugin install agent-hub@agent-infra; fi

# 5. hub-node LaunchAgent
say "5/6 hub-node LaunchAgent"
if [ "$SKIP_NODE" = 1 ]; then echo "skipped (--skip-node)"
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

echo
echo "Done. Open a NEW terminal (so ~/.zshenv applies), run 'claude', then follow docs/runbooks/macbook.md."
