#!/usr/bin/env bash
# The keeper's LaunchAgent (scripts/keeper.sh). It takes the place of the hung-service watchdog: never both.
#   integrations/launchd/install-keeper.sh              says what it would do and changes NOTHING
#   integrations/launchd/install-keeper.sh --load       adopts this checkout's keeper, takes the old watchdog out, loads it (60 s)
#   integrations/launchd/install-keeper.sh --uninstall  boots it out and removes the plist
# Env overrides (tests): AGENTS_DIR, LAUNCHCTL, SKIP_LINT.
set -euo pipefail
LABEL=com.agent-infra.keeper; OLD=com.agent-infra.watchdog
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
# shellcheck source=lib.sh
. "$REPO/integrations/launchd/lib.sh"
AGENTS_DIR="${AGENTS_DIR:-$HOME/Library/LaunchAgents}"; LAUNCHCTL="${LAUNCHCTL:-launchctl}"
DEST="$AGENTS_DIR/$LABEL.plist"; UID_="$(id -u)"

case "${1:-}" in
  "")
    cat <<TXT
The keeper: nothing was changed. Once a minute it looks at the hub, the Brain, its database and the local AI model. As installed it
only writes what it would repair (scripts/keeper.sh report). HUB_KEEPER_ON="hub,brain-mcp" in prod.env names the services it may
really repair, at most twice an hour each.   Install:  integrations/launchd/install-keeper.sh --load
TXT
    ;;
  --load)
    "$REPO/scripts/keeper.sh" adopt
    mkdir -p "$AGENTS_DIR" "$HOME/Library/Logs/agent-infra"
    "$LAUNCHCTL" bootout "gui/$UID_/$OLD" 2>/dev/null || true
    rm -f "$AGENTS_DIR/$OLD.plist"
    sed -e "s|__REPO__|$REPO|g" -e "s|__HOME__|$HOME|g" "$REPO/integrations/launchd/$LABEL.plist" > "$DEST"
    chmod 644 "$DEST"
    [ "${SKIP_LINT:-0}" = 1 ] || plist_lint "$DEST" >/dev/null
    launchd_reload "$LABEL" "$DEST" --scheduled || exit 1
    echo "installed $LABEL (every 60 s)."
    ;;
  --uninstall)
    "$LAUNCHCTL" bootout "gui/$UID_/$LABEL" 2>/dev/null || true
    rm -f "$DEST" "${AGENT_INFRA_DATA:-$HOME/Library/Application Support/agent-infra}/run/beats/keeper.json"  # nobody is to miss it
    echo "removed $LABEL"
    ;;
  *) echo "usage: install-keeper.sh [--load|--uninstall]" >&2; exit 2 ;;
esac
