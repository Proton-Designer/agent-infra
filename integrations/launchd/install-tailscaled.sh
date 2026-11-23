#!/usr/bin/env bash
# Install userspace tailscaled as a LaunchAgent (no sudo) and a `ts` wrapper bound to its socket.
#   integrations/launchd/install-tailscaled.sh            then: ts up --hostname=mini   (prints a login URL)
#   integrations/launchd/install-tailscaled.sh --uninstall
# scripts/tailscale-expose.sh uses it via TAILSCALE_BIN=~/.local/bin/ts.
set -euo pipefail
LABEL=com.agent-infra.tailscaled
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
# shellcheck source=lib.sh
. "$REPO/integrations/launchd/lib.sh"
STATE="$HOME/Library/Application Support/agent-infra/tailscale"
DEST="$HOME/Library/LaunchAgents/$LABEL.plist"
if [ "${1:-}" = "--uninstall" ]; then
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true; rm -f "$DEST" "$HOME/.local/bin/ts"; echo "removed $LABEL"; exit 0
fi
[ -x /opt/homebrew/opt/tailscale/bin/tailscaled ] || { echo "brew install tailscale first" >&2; exit 1; }
mkdir -p "$STATE" "$HOME/Library/LaunchAgents" "$HOME/Library/Logs/agent-infra" "$HOME/.local/bin"; chmod 700 "$STATE"
sed -e "s|__STATE__|$STATE|g" -e "s|__HOME__|$HOME|g" "$REPO/integrations/launchd/$LABEL.plist" > "$DEST"; chmod 644 "$DEST"
cat > "$HOME/.local/bin/ts" <<WRAP
#!/bin/sh
exec /opt/homebrew/opt/tailscale/bin/tailscale --socket="$STATE/tailscaled.sock" "\$@"
WRAP
chmod 755 "$HOME/.local/bin/ts"
launchd_reload "$LABEL" "$DEST" || exit 1
echo "installed $LABEL; CLI wrapper: ~/.local/bin/ts"
