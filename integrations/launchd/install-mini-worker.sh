#!/usr/bin/env bash
# Install mini-worker as a LaunchAgent on the Mini (needs the user: it changes their login items).
#   integrations/launchd/install-mini-worker.sh [hub-url]        default http://127.0.0.1:8700
#   integrations/launchd/install-mini-worker.sh --uninstall
# Before the first start (see docs/runbooks/mini-worker.md):
#   scripts/hub-dev.sh agent mini-worker --kind sdk_worker --scopes hub:read,hub:send,hub:tasks,brain:read
#   security add-generic-password -a mini-worker -s agent-hub-worker -w '<hub token>'
#   (no API key: the worker uses the Claude Code login of THIS user, the subscription's Agent SDK credit.
#    Check once, interactively: `claude` must be logged in as the account whose credit it should use.)
#   for an API key instead: HUB_WORKER_AUTH=api_key + security add-generic-password -a mini-worker -s agent-hub-worker-anthropic -w '<key>'
set -euo pipefail
LABEL=com.agent-infra.mini-worker
DEST="$HOME/Library/LaunchAgents/$LABEL.plist"
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
# shellcheck source=lib.sh
. "$REPO/integrations/launchd/lib.sh"

if [ "${1:-}" = "--uninstall" ]; then
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  rm -f "$DEST"
  echo "removed $LABEL"
  exit 0
fi

HUB_URL="${1:-http://127.0.0.1:8700}"
[[ "$HUB_URL" =~ ^https?://[A-Za-z0-9.:_/-]+$ ]] || { echo "hub url has unexpected characters" >&2; exit 1; }
[[ "$HUB_URL" =~ ^https://|^http://(127\.0\.0\.1|localhost)([:/]|$) ]] || { echo "hub url must be https, or http on a loopback host (the hub token is sent in a header)" >&2; exit 1; }
UV="$(command -v uv)" || { echo "uv not found: brew install uv" >&2; exit 1; }

mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs/agent-infra"
sed -e "s|__REPO__|$REPO|g" -e "s|__HOME__|$HOME|g" -e "s|__UV__|$UV|g" -e "s|__HUB_URL__|$HUB_URL|g" \
    "$REPO/integrations/launchd/$LABEL.plist" > "$DEST"
chmod 644 "$DEST"
plutil -lint "$DEST" >/dev/null
launchd_reload "$LABEL" "$DEST" || exit 1
echo "installed $LABEL (logs: ~/Library/Logs/agent-infra/mini-worker.log)"
