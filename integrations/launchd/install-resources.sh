#!/usr/bin/env bash
# Resources program LaunchAgent (python -m hub_teams.resources).
#   integrations/launchd/install-resources.sh              says what it would do and changes NOTHING
#   integrations/launchd/install-resources.sh --load       renders the plist into ~/Library/LaunchAgents and bootstraps it
#   integrations/launchd/install-resources.sh --uninstall  boots it out and removes the plist
# Env overrides (tests): AGENTS_DIR, LAUNCHCTL, SKIP_LINT, HUB_MACHINE.
set -euo pipefail
LABEL=com.agent-infra.resources
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
# shellcheck source=lib.sh
. "$REPO/integrations/launchd/lib.sh"
AGENTS_DIR="${AGENTS_DIR:-$HOME/Library/LaunchAgents}"; LAUNCHCTL="${LAUNCHCTL:-launchctl}"
DEST="$AGENTS_DIR/$LABEL.plist"; UID_="$(id -u)"

case "${1:-}" in
  "")
    cat <<TXT
Resources program: nothing was changed. It reads memory, disk, CPU and who holds them, and writes resources.json and one
history line a minute. It stops, deletes and restarts nothing.   Install:  integrations/launchd/install-resources.sh --load
TXT
    ;;
  --load)
    mkdir -p "$AGENTS_DIR" "$HOME/Library/Logs/agent-infra"
    sed -e "s|__REPO__|$REPO|g" -e "s|__HOME__|$HOME|g" -e "s|__MACHINE__|${HUB_MACHINE:-mini}|g" \
      "$REPO/integrations/launchd/$LABEL.plist" > "$DEST"
    chmod 644 "$DEST"
    [ "${SKIP_LINT:-0}" = 1 ] || plist_lint "$DEST" >/dev/null
    launchd_reload "$LABEL" "$DEST" || exit 1
    echo "installed $LABEL."
    ;;
  --uninstall)
    "$LAUNCHCTL" bootout "gui/$UID_/$LABEL" 2>/dev/null || true
    rm -f "$DEST"
    echo "removed $LABEL"
    ;;
  *) echo "usage: install-resources.sh [--load|--uninstall]" >&2; exit 2 ;;
esac
