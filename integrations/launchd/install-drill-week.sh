#!/usr/bin/env bash
# The weekly drill's LaunchAgent (phase 12). Run it from the DEPLOY checkout, so the job runs the released code.
#   integrations/launchd/install-drill-week.sh              prints what to do and changes NOTHING
#   integrations/launchd/install-drill-week.sh --load       renders the plist into ~/Library/LaunchAgents and bootstraps it
#   integrations/launchd/install-drill-week.sh --uninstall  boots it out and removes the plist
# Loading it switches nothing on: the file <data>/run/drill-week.on does. Env overrides (tests): AGENTS_DIR, LAUNCHCTL.
set -euo pipefail
LABEL=com.agent-infra.drill-week
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
# shellcheck source=lib.sh
. "$REPO/integrations/launchd/lib.sh"
AGENTS_DIR="${AGENTS_DIR:-$HOME/Library/LaunchAgents}"; LAUNCHCTL="${LAUNCHCTL:-launchctl}"
DEST="$AGENTS_DIR/$LABEL.plist"; UID_="$(id -u)"

case "${1:-}" in
  "")
    cat <<TXT
Weekly drill: nothing was changed.
1. from the deploy checkout: integrations/launchd/install-drill-week.sh --load    (00:30 daily; does nothing while off)
2. watch one run by day: .venv/bin/python -m scripts.breakit.weekly --any-time    (needs the switch of step 3)
3. switch it on:  touch "\$HOME/Library/Application Support/agent-infra/run/drill-week.on"    (off: remove that file)
docs/runbooks/drill-week.md says what it costs and what it writes.
TXT
    ;;
  --load)
    mkdir -p "$AGENTS_DIR" "$HOME/Library/Logs/agent-infra"
    sed -e "s|__REPO__|$REPO|g" -e "s|__HOME__|$HOME|g" "$REPO/integrations/launchd/$LABEL.plist" > "$DEST"
    chmod 644 "$DEST"
    [ "${SKIP_LINT:-0}" = 1 ] || plist_lint "$DEST" >/dev/null
    launchd_reload "$LABEL" "$DEST" --scheduled || exit 1
    echo "installed $LABEL (00:30 daily; off until the switch file exists)"
    ;;
  --uninstall)
    "$LAUNCHCTL" bootout "gui/$UID_/$LABEL" 2>/dev/null || true
    rm -f "$DEST"
    echo "removed $LABEL"
    ;;
  *) echo "usage: install-drill-week.sh [--load|--uninstall]" >&2; exit 2 ;;
esac
