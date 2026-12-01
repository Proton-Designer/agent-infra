#!/usr/bin/env bash
# Disk sweep LaunchAgent (DISK-HYGIENE). Run it from the DEPLOY checkout, so the job runs production code.
#   integrations/launchd/install-disk-sweep.sh              prints what to do and changes NOTHING
#   integrations/launchd/install-disk-sweep.sh --load       renders the plist into ~/Library/LaunchAgents and bootstraps it
#   integrations/launchd/install-disk-sweep.sh --uninstall  boots it out and removes the plist
# Env overrides (tests): AGENTS_DIR, LAUNCHCTL, UV, SKIP_LINT.
set -euo pipefail
LABEL=com.agent-infra.disk-sweep
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
# shellcheck source=lib.sh
. "$REPO/integrations/launchd/lib.sh"
AGENTS_DIR="${AGENTS_DIR:-$HOME/Library/LaunchAgents}"; LAUNCHCTL="${LAUNCHCTL:-launchctl}"
UV="${UV:-$(command -v uv || true)}"
DEST="$AGENTS_DIR/$LABEL.plist"; UID_="$(id -u)"

case "${1:-}" in
  "")
    cat <<TXT
Disk sweep: nothing was changed.
1. see what it would remove: uv run python scripts/disk_sweep.py
2. from the deploy checkout: integrations/launchd/install-disk-sweep.sh --load    (04:15 daily)
TXT
    ;;
  --load)
    [ -n "$UV" ] || { echo "uv not found" >&2; exit 1; }
    mkdir -p "$AGENTS_DIR" "$HOME/Library/Logs/agent-infra"
    sed -e "s|__REPO__|$REPO|g" -e "s|__HOME__|$HOME|g" -e "s|__UV__|$UV|g" "$REPO/integrations/launchd/$LABEL.plist" > "$DEST"
    chmod 644 "$DEST"
    [ "${SKIP_LINT:-0}" = 1 ] || plutil -lint "$DEST" >/dev/null
    launchd_reload "$LABEL" "$DEST" --scheduled || exit 1
    echo "installed $LABEL (04:15 daily)"
    ;;
  --uninstall)
    "$LAUNCHCTL" bootout "gui/$UID_/$LABEL" 2>/dev/null || true
    rm -f "$DEST"
    echo "removed $LABEL"
    ;;
  *) echo "usage: install-disk-sweep.sh [--load|--uninstall]" >&2; exit 2 ;;
esac
