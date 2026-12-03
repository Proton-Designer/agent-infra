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
UID_="$(id -u)"
LABELS="$LABEL $LABEL-leaks"  # the daily sweep and the 30-minute leak sweep (DISK-LEAK)

case "${1:-}" in
  "")
    cat <<TXT
Disk sweep: nothing was changed.
1. see what it would remove: uv run python scripts/disk_sweep.py
2. from the deploy checkout: integrations/launchd/install-disk-sweep.sh --load    (04:15 daily, plus the 30-minute leak sweep)
TXT
    ;;
  --load)
    [ -n "$UV" ] || { echo "uv not found" >&2; exit 1; }
    mkdir -p "$AGENTS_DIR" "$HOME/Library/Logs/agent-infra"
    for L in $LABELS; do
      DEST="$AGENTS_DIR/$L.plist"
      sed -e "s|__REPO__|$REPO|g" -e "s|__HOME__|$HOME|g" -e "s|__UV__|$UV|g" "$REPO/integrations/launchd/$L.plist" > "$DEST"
      chmod 644 "$DEST"
      [ "${SKIP_LINT:-0}" = 1 ] || plutil -lint "$DEST" >/dev/null
      launchd_reload "$L" "$DEST" --scheduled || exit 1
      echo "installed $L"
    done
    ;;
  --uninstall)
    for L in $LABELS; do
      "$LAUNCHCTL" bootout "gui/$UID_/$L" 2>/dev/null || true
      rm -f "$AGENTS_DIR/$L.plist"
      echo "removed $L"
    done
    ;;
  *) echo "usage: install-disk-sweep.sh [--load|--uninstall]" >&2; exit 2 ;;
esac
