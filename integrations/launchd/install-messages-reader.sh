#!/usr/bin/env bash
# Messages reader LaunchAgent (Board part E, docs/board/MINI-SETUP.md). Build the program first:
# integrations/messages-reader/build.sh. This script never builds or replaces it.
#   integrations/launchd/install-messages-reader.sh              prints what to do and changes NOTHING
#   integrations/launchd/install-messages-reader.sh --load       makes its folder (0700), renders the plist into
#                                                                ~/Library/LaunchAgents and bootstraps it
#   integrations/launchd/install-messages-reader.sh --uninstall  boots it out; removes the plist, the socket and the allow list
# Env overrides (tests): AGENTS_DIR, LAUNCHCTL, SKIP_LINT.
set -euo pipefail
LABEL=com.agent-infra.messages-reader
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
# shellcheck source=lib.sh
. "$REPO/integrations/launchd/lib.sh"
AGENTS_DIR="${AGENTS_DIR:-$HOME/Library/LaunchAgents}"; LAUNCHCTL="${LAUNCHCTL:-launchctl}"
DEST="$AGENTS_DIR/$LABEL.plist"; UID_="$(id -u)"
SUPPORT="$HOME/Library/Application Support/agent-infra"
BIN="$SUPPORT/bin/messages-reader"; FOLDER="$SUPPORT/messages-reader"

case "${1:-}" in
  "")
    cat <<TXT
Messages reader: nothing was changed. Once:
1. build it:      integrations/messages-reader/build.sh
2. start it:      integrations/launchd/install-messages-reader.sh --load
3. permission:    System Settings > Privacy & Security > Full Disk Access: +, Command-Shift-G, paste, add, switch on:
                  $BIN
4. restart it:    launchctl kickstart -k gui/$UID_/$LABEL
5. proof:         uv run python scripts/board_check_messages.py --hub-db "\$DB"
TXT
    ;;
  --load)
    [ -x "$BIN" ] || { echo "not built yet: run integrations/messages-reader/build.sh first" >&2; exit 1; }
    mkdir -p "$AGENTS_DIR" "$HOME/Library/Logs/agent-infra" "$FOLDER"
    chmod 700 "$FOLDER"
    sed -e "s|__HOME__|$HOME|g" "$REPO/integrations/launchd/$LABEL.plist" > "$DEST"
    chmod 644 "$DEST"
    [ "${SKIP_LINT:-0}" = 1 ] || plist_lint "$DEST" >/dev/null
    launchd_reload "$LABEL" "$DEST" || exit 1
    echo "installed $LABEL (version $("$BIN" --version))."
    ;;
  --uninstall)
    "$LAUNCHCTL" bootout "gui/$UID_/$LABEL" >/dev/null 2>&1 || true
    # what counts is that it is gone: one that was not loaded makes bootout fail too. A stop takes a moment.
    end=$((SECONDS + ${LAUNCHD_GONE_S:-25}))
    while "$LAUNCHCTL" print "gui/$UID_/$LABEL" >/dev/null 2>&1; do
      if [ "$SECONDS" -ge "$end" ]; then
        echo "$LABEL is still loaded, nothing was removed. Stop it: $LAUNCHCTL bootout gui/$UID_/$LABEL, then run this again." >&2
        exit 1
      fi
      sleep "${LAUNCHD_POLL_S:-1}"
    done
    rm -f "$DEST" "$FOLDER/reader.sock" "$FOLDER/allowed"
    echo "removed $LABEL. The program is still there ($BIN): remove it and its entry under Full Disk Access by hand."
    ;;
  *) echo "usage: install-messages-reader.sh [--load|--uninstall]" >&2; exit 2 ;;
esac
