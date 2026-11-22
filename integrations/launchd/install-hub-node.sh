#!/usr/bin/env bash
# Install hub-node as a LaunchAgent on THIS machine (needs the user: it changes their login items).
#   integrations/launchd/install-hub-node.sh <machine> [hub-url]     e.g. mini  or  macbook https://mini.tailnet.ts.net/hub
#   integrations/launchd/install-hub-node.sh --uninstall
# Before the first start put the machine launcher token in the Keychain (shown once by `hub agent create`):
#   security add-generic-password -a <machine> -s agent-hub-node -w '<token>'   (hub:read only; the plugin's
#   spawn token is a different item, agent-hub-launcher)
set -euo pipefail
LABEL=com.agent-infra.hub-node
DEST="$HOME/Library/LaunchAgents/$LABEL.plist"
REPO="$(cd "$(dirname "$0")/../.." && pwd)"

if [ "${1:-}" = "--uninstall" ]; then
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  rm -f "$DEST"
  echo "removed $LABEL"
  exit 0
fi

MACHINE="${1:?usage: $0 <machine> [hub-url]}"
HUB_URL="${2:-http://127.0.0.1:8700}"
[[ "$MACHINE" =~ ^[a-z0-9][a-z0-9-]{0,31}$ ]] || { echo "machine must be like 'mini'" >&2; exit 1; }
[[ "$HUB_URL" =~ ^https?://[A-Za-z0-9._:/-]+$ ]] || { echo "hub-url has characters that are not allowed" >&2; exit 1; }
UV="$(command -v uv)" || { echo "uv not found: brew install uv" >&2; exit 1; }

mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs/agent-infra"
sed -e "s|__REPO__|$REPO|g" -e "s|__HOME__|$HOME|g" -e "s|__MACHINE__|$MACHINE|g" \
    -e "s|__UV__|$UV|g" -e "s|__HUB_URL__|$HUB_URL|g" \
    "$REPO/integrations/launchd/$LABEL.plist" > "$DEST"
chmod 644 "$DEST"
plutil -lint "$DEST" >/dev/null
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$DEST"
echo "installed $LABEL for machine '$MACHINE' (logs: ~/Library/Logs/agent-infra/hub-node.log)"
