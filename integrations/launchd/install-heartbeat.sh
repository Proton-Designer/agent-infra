#!/usr/bin/env bash
# Dead man's switch LaunchAgent (TASK-238).
#   integrations/launchd/install-heartbeat.sh              PRINTS the setup commands and changes NOTHING
#   integrations/launchd/install-heartbeat.sh --load       renders the plist into ~/Library/LaunchAgents and bootstraps it (60 s)
#   integrations/launchd/install-heartbeat.sh --uninstall  boots it out and removes the plist
# Env overrides (tests): AGENTS_DIR, LAUNCHCTL, SECURITY, SKIP_LINT.
set -euo pipefail
LABEL=com.agent-infra.heartbeat
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
# shellcheck source=lib.sh
. "$REPO/integrations/launchd/lib.sh"
AGENTS_DIR="${AGENTS_DIR:-$HOME/Library/LaunchAgents}"; LAUNCHCTL="${LAUNCHCTL:-launchctl}"; SECURITY="${SECURITY:-security}"
DEST="$AGENTS_DIR/$LABEL.plist"; UID_="$(id -u)"

case "${1:-}" in
  "")
    cat <<TXT
Dead man's switch: nothing was changed. Once:

1. choose the off-site service (C5): a Healthchecks.io check (period 1 min, grace 3 min), and/or an ntfy topic that is NOT the
   one the hub uses. Put what you chose in ~/Library/Application Support/agent-infra/prod.env:
     HUB_HEARTBEAT_URL=<ping URL of the check>
     HUB_HEARTBEAT_NTFY=<full ntfy topic URL>
2. the hub identity, read only; its token is printed ONCE:
     scripts/prod.sh hub agent create heartbeat --kind sdk_worker --tier local --scopes hub:read
3. the token into the Keychain (paste it at the prompt; do not put it on a command line):
     security add-generic-password -a heartbeat -s agent-hub-heartbeat -w
4. load the job:
     integrations/launchd/install-heartbeat.sh --load
5. try it: scripts/heartbeat.sh ; echo \$?      (0 = healthy and pinged; the log is ~/Library/Logs/agent-infra/heartbeat.log)
TXT
    ;;
  --load)
    "$SECURITY" find-generic-password -a heartbeat -s agent-hub-heartbeat >/dev/null 2>&1 \
      || echo "WARNING: no Keychain item agent-hub-heartbeat yet: the job will exit 2 until step 3 is done" >&2
    mkdir -p "$AGENTS_DIR" "$HOME/Library/Logs/agent-infra"
    sed -e "s|__REPO__|$REPO|g" -e "s|__HOME__|$HOME|g" "$REPO/integrations/launchd/$LABEL.plist" > "$DEST"
    chmod 644 "$DEST"
    [ "${SKIP_LINT:-0}" = 1 ] || plutil -lint "$DEST" >/dev/null
    launchd_reload "$LABEL" "$DEST" --scheduled || exit 1
    echo "installed $LABEL (every 60 s)."
    ;;
  --uninstall)
    "$LAUNCHCTL" bootout "gui/$UID_/$LABEL" 2>/dev/null || true
    rm -f "$DEST"
    echo "removed $LABEL"
    ;;
  *) echo "usage: install-heartbeat.sh [--load|--uninstall]" >&2; exit 2 ;;
esac
