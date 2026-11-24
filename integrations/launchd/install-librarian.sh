#!/usr/bin/env bash
# Install the Brain librarian on THIS machine (TASK-097): the instructions folder OUTSIDE the repo, then the watchdog LaunchAgent.
#   integrations/launchd/install-librarian.sh [<machine> [hub-url]]     default: mini http://127.0.0.1:8700
#   integrations/launchd/install-librarian.sh --uninstall               remove the LaunchAgent and stop the session (the folder is kept)
# 1. copies integrations/librarian/ to ~/.agent-infra/librarian/ (CLAUDE.md, .claude/settings.json, the brain_write MCP config), mode 0700. The folder is not
#    inside the repo, so the repo's build CLAUDE.md is never loaded by the librarian.
# 2. needs the hub identity's token in the Keychain (item agent-hub-librarian, account = machine). Without it the files are installed
#    but the watchdog is NOT loaded (a nameless librarian would be useless); the exact commands are printed.
# 3. renders the plist (absolute PATH incl. ~/.local/bin) and loads it with launchd_reload.
# First start needs Ayman once: `tmux attach -t librarian`, accept the folder-trust prompt (and sign in if asked), detach with Ctrl-b d.
# Env overrides (tests): LAUNCHCTL, SECURITY, LIBRARIAN_DIR, CLAUDE_BIN, TMUX_BIN, RESOLVER_SHELL, RESOLVE_DIRS.
set -euo pipefail
LABEL=com.agent-infra.librarian
LAUNCHCTL="${LAUNCHCTL:-launchctl}"
SECURITY="${SECURITY:-security}"
DEST="$HOME/Library/LaunchAgents/$LABEL.plist"
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
DIR="${LIBRARIAN_DIR:-$HOME/.agent-infra/librarian}"
# shellcheck source=lib.sh
. "$REPO/integrations/launchd/lib.sh"

if [ "${1:-}" = "--uninstall" ]; then
  "$LAUNCHCTL" bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  rm -f "$DEST"
  "$REPO/scripts/librarian.sh" stop >/dev/null 2>&1 || true
  echo "removed $LABEL (the folder $DIR is kept)"
  exit 0
fi

MACHINE="${1:-mini}"
HUB_URL="${2:-http://127.0.0.1:8700}"
[[ "$MACHINE" =~ ^[a-z0-9][a-z0-9-]{0,31}$ ]] || { echo "machine must be like 'mini'" >&2; exit 1; }
[[ "$HUB_URL" =~ ^https?://[A-Za-z0-9._:/-]+$ ]] || { echo "hub-url has characters that are not allowed" >&2; exit 1; }
[[ "$DIR" =~ ^/[A-Za-z0-9._/@+-]+$ ]] || { echo "LIBRARIAN_DIR has characters that are not allowed" >&2; exit 1; }
# shellcheck source=resolve-bin.sh
. "$REPO/integrations/launchd/resolve-bin.sh"
CLAUDE="$(resolve_bin claude)" || { echo "claude not found (login shell PATH, ~/.local/bin, /opt/homebrew/bin, /usr/local/bin): install Claude Code first, or set CLAUDE_BIN=/absolute/path" >&2; exit 1; }
TMUX_PATH="$(resolve_bin tmux)" || { echo "tmux not found: brew install tmux" >&2; exit 1; }

# 1. the instructions folder, outside the repo
mkdir -p "$DIR/.claude"
chmod 700 "$DIR"
install -m 644 "$REPO/integrations/librarian/CLAUDE.md" "$DIR/CLAUDE.md"
install -m 644 "$REPO/docs/brain-structure.md" "$DIR/BRAIN-STRUCTURE.md"
install -m 644 "$REPO/integrations/librarian/settings.json" "$DIR/.claude/settings.json"
# brain_write (TASK-160): the stdio MCP server that edits Brain notes in place with the Drive service account (scope drive, Atlas only).
# The project-level MCP config of the librarian's folder; settings.json lists it in enabledMcpjsonServers so there is no approval prompt.
sed -e "s|__REPO__|$REPO|g" "$REPO/integrations/librarian/mcp.json" > "$DIR/librarian-mcp.tmp"
chmod 644 "$DIR/librarian-mcp.tmp"
mv -f "$DIR/librarian-mcp.tmp" "$DIR/.mcp.json"
echo "installed the librarian instructions in $DIR"

# 2. the identity
if ! "$SECURITY" find-generic-password -a "$MACHINE" -s agent-hub-librarian >/dev/null 2>&1; then
  echo "NOT starting the watchdog: Keychain item agent-hub-librarian (account '$MACHINE') is missing. On this Mac:"
  echo "    scripts/prod.sh hub agent create librarian --kind claude_code --tier local --machine $MACHINE \\"
  echo "        --scopes hub:read,hub:send,hub:rooms,hub:tasks,brain:read,brain:read_content"
  echo "  it prints a token ONCE; store it (hidden prompt, nothing on a command line):"
  echo "    read -r -s -p 'token: ' T; echo; printf 'add-generic-password -U -a $MACHINE -s agent-hub-librarian -w %s\\n' \"\$T\" | security -i; unset T"
  echo "  then rerun this installer."
  exit 0
fi

# 3. the watchdog LaunchAgent
LPATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
for b in "$CLAUDE" "$TMUX_PATH"; do
  case ":$LPATH:" in *":$(dirname "$b"):"*) ;; *) LPATH="$LPATH:$(dirname "$b")" ;; esac
done
mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs/agent-infra"
sed -e "s|__REPO__|$REPO|g" -e "s|__HOME__|$HOME|g" -e "s|__MACHINE__|$MACHINE|g" \
    -e "s|__HUB_URL__|$HUB_URL|g" -e "s|__PATH__|$LPATH|g" \
    "$REPO/integrations/launchd/$LABEL.plist" > "$DEST"
chmod 644 "$DEST"
plutil -lint "$DEST" >/dev/null
launchd_reload "$LABEL" "$DEST" || exit 1
echo "installed $LABEL for machine '$MACHINE' (logs: ~/Library/Logs/agent-infra/librarian.log). First start: tmux attach -t librarian, accept the folder-trust prompt, detach with Ctrl-b d."
