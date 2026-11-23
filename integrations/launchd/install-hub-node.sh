#!/usr/bin/env bash
# Install hub-node as a LaunchAgent on THIS machine (needs the user: it changes their login items).
#   integrations/launchd/install-hub-node.sh <machine> [hub-url]     e.g. mini  or  macbook https://mini.tailnet.ts.net/hub
#   integrations/launchd/install-hub-node.sh --uninstall
# It finds claude / tmux / uv the way YOUR login shell does (zsh -lc 'command -v ...', then ~/.local/bin, /opt/homebrew/bin,
# /usr/local/bin) and writes their absolute paths + a PATH that includes ~/.local/bin into the plist: a LaunchAgent's PATH is
# minimal, and without this a resume wake fails (TASK-067). It refuses if claude is not found.
# Env overrides (tests): CLAUDE_BIN, TMUX_BIN, UV_BIN, RESOLVER_SHELL, LAUNCHCTL.
# Before the first start put the machine launcher token in the Keychain (shown once by `hub agent create`):
#   security add-generic-password -a <machine> -s agent-hub-node -w '<token>'   (hub:read only; the plugin's
#   spawn token is a different item, agent-hub-launcher)
set -euo pipefail
LABEL=com.agent-infra.hub-node
LAUNCHCTL="${LAUNCHCTL:-launchctl}"
DEST="$HOME/Library/LaunchAgents/$LABEL.plist"
REPO="$(cd "$(dirname "$0")/../.." && pwd)"

if [ "${1:-}" = "--uninstall" ]; then
  "$LAUNCHCTL" bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  rm -f "$DEST"
  echo "removed $LABEL"
  exit 0
fi

MACHINE="${1:?usage: $0 <machine> [hub-url]}"
HUB_URL="${2:-http://127.0.0.1:8700}"
[[ "$MACHINE" =~ ^[a-z0-9][a-z0-9-]{0,31}$ ]] || { echo "machine must be like 'mini'" >&2; exit 1; }
[[ "$HUB_URL" =~ ^https?://[A-Za-z0-9._:/-]+$ ]] || { echo "hub-url has characters that are not allowed" >&2; exit 1; }
# shellcheck source=resolve-bin.sh
. "$REPO/integrations/launchd/resolve-bin.sh"
UV="$(resolve_bin uv)" || { echo "uv not found: brew install uv" >&2; exit 1; }
CLAUDE="$(resolve_bin claude)" || { echo "claude not found (looked in your login shell's PATH, ~/.local/bin, /opt/homebrew/bin, /usr/local/bin): install Claude Code first (https://claude.com/claude-code), or set CLAUDE_BIN=/absolute/path/to/claude. Without it a resume wake cannot run." >&2; exit 1; }
TMUX_PATH="$(resolve_bin tmux)" || { echo "warning: tmux not found: tmux wakes will fail with tmux_not_found (brew install tmux)" >&2; TMUX_PATH=""; }
# PATH for the node and its children: ~/.local/bin first, the usual dirs, and the directories of what we resolved (deduplicated)
NODE_PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
for b in "$CLAUDE" "$TMUX_PATH" "$UV"; do
  [ -n "$b" ] || continue
  case ":$NODE_PATH:" in *":$(dirname "$b"):"*) ;; *) NODE_PATH="$(dirname "$b"):$NODE_PATH" ;; esac
done

mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs/agent-infra"
sed -e "s|__REPO__|$REPO|g" -e "s|__HOME__|$HOME|g" -e "s|__MACHINE__|$MACHINE|g" \
    -e "s|__UV__|$UV|g" -e "s|__HUB_URL__|$HUB_URL|g" \
    -e "s|__CLAUDE__|$CLAUDE|g" -e "s|__TMUX__|$TMUX_PATH|g" -e "s|__PATH__|$NODE_PATH|g" \
    "$REPO/integrations/launchd/$LABEL.plist" > "$DEST"
chmod 644 "$DEST"
plutil -lint "$DEST" >/dev/null
"$LAUNCHCTL" bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
"$LAUNCHCTL" bootstrap "gui/$(id -u)" "$DEST"
echo "installed $LABEL for machine '$MACHINE' (claude: $CLAUDE; logs: ~/Library/Logs/agent-infra/hub-node.log)"
