#!/usr/bin/env bash
# Hung-service watchdog LaunchAgent (scripts/watchdog.sh).
#   integrations/launchd/install-watchdog.sh              says what it would do and changes NOTHING
#   integrations/launchd/install-watchdog.sh --load       renders the plist into ~/Library/LaunchAgents and bootstraps it (60 s)
#   integrations/launchd/install-watchdog.sh --uninstall  boots it out and removes the plist
# Env overrides (tests): AGENTS_DIR, LAUNCHCTL, SKIP_LINT.
set -euo pipefail
LABEL=com.agent-infra.watchdog
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
# shellcheck source=lib.sh
. "$REPO/integrations/launchd/lib.sh"
AGENTS_DIR="${AGENTS_DIR:-$HOME/Library/LaunchAgents}"; LAUNCHCTL="${LAUNCHCTL:-launchctl}"
DEST="$AGENTS_DIR/$LABEL.plist"; UID_="$(id -u)"

case "${1:-}" in
  "")
    cat <<TXT
Hung-service watchdog: nothing was changed. It looks every 60 s for a hub, brain-mcp or indexer that has answered nothing for
5 minutes. As installed it only observes (scripts/watchdog.sh report). HUB_WATCHDOG=on in prod.env lets it restart them,
at most twice an hour each; off silences it.   Install:  integrations/launchd/install-watchdog.sh --load
TXT
    ;;
  --load)
    mkdir -p "$AGENTS_DIR" "$HOME/Library/Logs/agent-infra"
    sed -e "s|__REPO__|$REPO|g" -e "s|__HOME__|$HOME|g" "$REPO/integrations/launchd/$LABEL.plist" > "$DEST"
    chmod 644 "$DEST"
    [ "${SKIP_LINT:-0}" = 1 ] || plist_lint "$DEST" >/dev/null
    launchd_reload "$LABEL" "$DEST" --scheduled || exit 1
    echo "installed $LABEL (every 60 s)."
    ;;
  --uninstall)
    "$LAUNCHCTL" bootout "gui/$UID_/$LABEL" 2>/dev/null || true
    rm -f "$DEST"
    echo "removed $LABEL"
    ;;
  *) echo "usage: install-watchdog.sh [--load|--uninstall]" >&2; exit 2 ;;
esac
