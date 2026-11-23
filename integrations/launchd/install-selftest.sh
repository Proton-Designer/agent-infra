#!/usr/bin/env bash
# Daily self-test LaunchAgent (TASK-064).
#   integrations/launchd/install-selftest.sh              PRINTS the setup commands (hub agent + Keychain item) and changes NOTHING
#   integrations/launchd/install-selftest.sh --load       renders the plist into ~/Library/LaunchAgents and bootstraps it (04:30 daily)
#   integrations/launchd/install-selftest.sh --uninstall  boots it out and removes the plist
# Env overrides (tests): AGENTS_DIR, LAUNCHCTL, SECURITY.
set -euo pipefail
LABEL=com.agent-infra.selftest
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
# shellcheck source=lib.sh
. "$REPO/integrations/launchd/lib.sh"
AGENTS_DIR="${AGENTS_DIR:-$HOME/Library/LaunchAgents}"; LAUNCHCTL="${LAUNCHCTL:-launchctl}"; SECURITY="${SECURITY:-security}"
DEST="$AGENTS_DIR/$LABEL.plist"; UID_="$(id -u)"

case "${1:-}" in
  "")
    cat <<TXT
Daily self-test: nothing was changed. The lead runs, once:

1. the hub agent (local tier; hub:read + hub:send + hub:tasks only), its token is printed ONCE:
     scripts/prod.sh hub agent create selftest --kind sdk_worker --tier local --scopes hub:read,hub:send,hub:tasks
2. the token into the Keychain (paste it at the prompt; do not put it on a command line you keep):
     security add-generic-password -a selftest -s agent-hub-selftest -w
3. load the job (04:30 daily, no KeepAlive, log ~/Library/Logs/agent-infra/selftest.log):
     integrations/launchd/install-selftest.sh --load
4. try it once now (posts one line to #ops; spends ONE mini-worker run):
     scripts/selftest.sh
TXT
    ;;
  --load)
    "$SECURITY" find-generic-password -a selftest -s agent-hub-selftest >/dev/null 2>&1 \
      || echo "WARNING: no Keychain item agent-hub-selftest yet: the job will exit 2 until step 2 is done" >&2
    mkdir -p "$AGENTS_DIR" "$HOME/Library/Logs/agent-infra"
    sed -e "s|__REPO__|$REPO|g" -e "s|__HOME__|$HOME|g" "$REPO/integrations/launchd/$LABEL.plist" > "$DEST"
    chmod 644 "$DEST"
    [ "${SKIP_LINT:-0}" = 1 ] || plutil -lint "$DEST" >/dev/null
    launchd_reload "$LABEL" "$DEST" --scheduled || exit 1
    echo "installed $LABEL (04:30 daily). Run once: scripts/selftest.sh"
    ;;
  --uninstall)
    "$LAUNCHCTL" bootout "gui/$UID_/$LABEL" 2>/dev/null || true
    rm -f "$DEST"
    echo "removed $LABEL"
    ;;
  *) echo "usage: install-selftest.sh [--load|--uninstall]" >&2; exit 2 ;;
esac
