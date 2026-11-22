#!/bin/bash
# Apply the measured Cua Driver speed settings (TASK-030). Idempotent; safe to re-run; also called by install.sh.
#
#   1. LaunchAgent: ThrottleInterval 1 (launchd's default 10 s made every daemon restart take ~9.7 s).
#      Reloads the agent ONLY when the installed plist differs from the one in this repo.
#   2. macctl on PATH: ~/.local/bin/macctl -> mac-control/bin/macctl (symlink).
#
# What it deliberately does NOT change (measured, no effect on latency): cursor motion/halo/float,
# agent cursor on/off, fast_path (off|guard|on: same ~2.7 s per 5-step batch). See bench/results-*.md.
# Usage: bash mac-control/scripts/apply-tuning.sh
set -euo pipefail

REPO_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
SRC="$REPO_DIR/mac-control/launchd/com.trycua.cua-driver.plist"
DST="$HOME/Library/LaunchAgents/com.trycua.cua-driver.plist"
LABEL="com.trycua.cua-driver"
log() { printf '==> %s\n' "$*"; }

plutil -lint "$SRC" >/dev/null

if [[ -f "$DST" ]] && cmp -s "$SRC" "$DST"; then
  log "LaunchAgent already up to date"
else
  log "Installing the LaunchAgent and reloading it (the daemon restarts once, ~2 s)"
  mkdir -p "$HOME/Library/LaunchAgents"
  cp "$SRC" "$DST"
  chmod 644 "$DST"
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  for _ in $(seq 1 50); do  # bootout is asynchronous: wait until the service is gone
    launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1 || break
    sleep 0.2
  done
  for _ in 1 2 3 4 5; do
    launchctl bootstrap "gui/$(id -u)" "$DST" 2>/dev/null && break
    sleep 1
  done
  for _ in $(seq 1 50); do
    cua-driver status >/dev/null 2>&1 && break
    sleep 0.2
  done
  cua-driver status | head -2
fi

mkdir -p "$HOME/.local/bin"
ln -sfn "$REPO_DIR/mac-control/bin/macctl" "$HOME/.local/bin/macctl"
log "macctl -> $HOME/.local/bin/macctl"
