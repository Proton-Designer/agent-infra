#!/usr/bin/env bash
# Weekly self-test LaunchAgents (SELFTEST-EXERCISE): weekly-drills (Sunday 04:00: graph rebuild drill; simulated reboot drill only when the
# team is quiet) and weekly-probe (Monday 10:30: content-free DM (no reply asked) to each live agent without a round trip). Both use the Keychain item the daily
# self-test uses (agent-hub-selftest), nothing new to create.
#   integrations/launchd/install-weekly.sh              PRINTS what it would do and changes NOTHING
#   integrations/launchd/install-weekly.sh --load       renders both plists into ~/Library/LaunchAgents and bootstraps them
#   integrations/launchd/install-weekly.sh --uninstall  boots both out and removes the plists
# Env overrides (tests): AGENTS_DIR, LAUNCHCTL, SECURITY.
set -euo pipefail
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
# shellcheck source=lib.sh
. "$REPO/integrations/launchd/lib.sh"
AGENTS_DIR="${AGENTS_DIR:-$HOME/Library/LaunchAgents}"; LAUNCHCTL="${LAUNCHCTL:-launchctl}"; SECURITY="${SECURITY:-security}"
UID_="$(id -u)"
LABELS=(com.agent-infra.weekly-drills com.agent-infra.weekly-probe)

case "${1:-}" in
  "")
    cat <<TXT
Weekly self-test jobs: nothing was changed. --load installs:
  com.agent-infra.weekly-drills  Sunday 04:00   scripts/weekly-drills.sh  (graph rebuild drill weekly; reboot drill monthly, first Sunday, only when quiet)
  com.agent-infra.weekly-probe   Monday 10:30   scripts/weekly-probe.sh   (content-free DM (no reply asked) to each live agent with no round trip in 5 days)
Needs the Keychain item agent-hub-selftest (the daily self-test's). Logs: ~/Library/Logs/agent-infra/weekly-*.log
TXT
    ;;
  --load)
    "$SECURITY" find-generic-password -a selftest -s agent-hub-selftest >/dev/null 2>&1 \
      || echo "WARNING: no Keychain item agent-hub-selftest yet: the jobs will exit 2 until it exists (see install-selftest.sh)" >&2
    mkdir -p "$AGENTS_DIR" "$HOME/Library/Logs/agent-infra"
    for label in "${LABELS[@]}"; do
      dest="$AGENTS_DIR/$label.plist"
      sed -e "s|__REPO__|$REPO|g" -e "s|__HOME__|$HOME|g" "$REPO/integrations/launchd/$label.plist" > "$dest"
      chmod 644 "$dest"
      [ "${SKIP_LINT:-0}" = 1 ] || plutil -lint "$dest" >/dev/null
      launchd_reload "$label" "$dest" --scheduled || exit 1
      echo "installed $label"
    done
    ;;
  --uninstall)
    for label in "${LABELS[@]}"; do
      "$LAUNCHCTL" bootout "gui/$UID_/$label" 2>/dev/null || true
      rm -f "$AGENTS_DIR/$label.plist"
      echo "removed $label"
    done
    ;;
  *) echo "usage: install-weekly.sh [--load|--uninstall]" >&2; exit 2 ;;
esac
