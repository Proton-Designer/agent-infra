#!/usr/bin/env bash
# Resources program LaunchAgent (python -m hub_teams.resources).
#   integrations/launchd/install-resources.sh              says what it would do and changes NOTHING
#   integrations/launchd/install-resources.sh --load       renders the plist into ~/Library/LaunchAgents and bootstraps it
#   integrations/launchd/install-resources.sh --uninstall  boots it out and removes the plist
# It installs the clean pass too (scripts.resources_clean), in practice. An action becomes real only when both Agent Hub
# leads switch it on (`python -m hub_teams.resources.control on KIND`); RESOURCES_CLEAN_TRIM, _FOLDERS and _CACHES (off |
# practice) given to --load can only hold one back. Old Docker images are only ever listed; RESOURCES_CLEAN_KEEP_IMAGES_FILE
# and RESOURCES_CLEAN_IMAGE_NAMES (comma separated) say which of them the list may call removable.
# Env overrides (tests): AGENTS_DIR, LAUNCHCTL, SKIP_LINT, HUB_MACHINE.
set -euo pipefail
LABEL=com.agent-infra.resources
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
# shellcheck source=lib.sh
. "$REPO/integrations/launchd/lib.sh"
AGENTS_DIR="${AGENTS_DIR:-$HOME/Library/LaunchAgents}"; LAUNCHCTL="${LAUNCHCTL:-launchctl}"
DEST="$AGENTS_DIR/$LABEL.plist"; UID_="$(id -u)"
CLEAN="$LABEL-clean"; CLEAN_DEST="$AGENTS_DIR/$CLEAN.plist"

case "${1:-}" in
  "")
    cat <<TXT
Resources program: nothing was changed. It reads memory, disk, CPU and who holds them, and writes resources.json and one
history line a minute. It stops, deletes and restarts nothing.   Install:  integrations/launchd/install-resources.sh --load
With it, a clean pass every 30 minutes, in practice: it writes what it would do and deletes nothing.
TXT
    ;;
  --load)
    mkdir -p "$AGENTS_DIR" "$HOME/Library/Logs/agent-infra"
    sed -e "s|__REPO__|$REPO|g" -e "s|__HOME__|$HOME|g" -e "s|__MACHINE__|${HUB_MACHINE:-mini}|g" \
      "$REPO/integrations/launchd/$LABEL.plist" > "$DEST"
    chmod 644 "$DEST"
    [ "${SKIP_LINT:-0}" = 1 ] || plist_lint "$DEST" >/dev/null
    launchd_reload "$LABEL" "$DEST" || exit 1
    sed -e "s|__REPO__|$REPO|g" -e "s|__HOME__|$HOME|g" -e "s|__TRIM__|${RESOURCES_CLEAN_TRIM:-}|g" \
      -e "s|__KEEP_FILE__|${RESOURCES_CLEAN_KEEP_IMAGES_FILE:-}|g" -e "s|__IMAGE_NAMES__|${RESOURCES_CLEAN_IMAGE_NAMES:-}|g" \
      -e "s|__FOLDERS__|${RESOURCES_CLEAN_FOLDERS:-}|g" -e "s|__CACHES__|${RESOURCES_CLEAN_CACHES:-}|g" \
      "$REPO/integrations/launchd/$CLEAN.plist" > "$CLEAN_DEST"
    chmod 644 "$CLEAN_DEST"
    [ "${SKIP_LINT:-0}" = 1 ] || plist_lint "$CLEAN_DEST" >/dev/null
    launchd_reload "$CLEAN" "$CLEAN_DEST" --scheduled || exit 1
    echo "installed $LABEL and $CLEAN."
    ;;
  --uninstall)
    "$LAUNCHCTL" bootout "gui/$UID_/$LABEL" 2>/dev/null || true
    "$LAUNCHCTL" bootout "gui/$UID_/$CLEAN" 2>/dev/null || true
    rm -f "$DEST" "$CLEAN_DEST"
    echo "removed $LABEL and $CLEAN"
    ;;
  *) echo "usage: install-resources.sh [--load|--uninstall]" >&2; exit 2 ;;
esac
