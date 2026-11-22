#!/bin/bash
# Remove Cua Driver, its Claude Code registration and skill link, and its macOS grants.
set -uo pipefail

BIN="$HOME/.local/bin/cua-driver"

claude mcp remove --scope user cua-driver 2>/dev/null || true
[[ -L "$HOME/.claude/skills/cua-driver" ]] && rm "$HOME/.claude/skills/cua-driver"

PLIST="$HOME/Library/LaunchAgents/com.trycua.cua-driver.plist"
launchctl bootout "gui/$(id -u)" "$PLIST" 2>/dev/null || true
rm -f "$PLIST"
[[ -x "$BIN" ]] && "$BIN" stop 2>/dev/null || true
tccutil reset Accessibility com.trycua.driver 2>/dev/null || true
tccutil reset ScreenCapture com.trycua.driver 2>/dev/null || true

# Upstream uninstaller removes /Applications/CuaDriver.app, ~/.local/bin/cua-driver
# and ~/.cua-driver. Read it before running if it has changed since 0.56.8.
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
curl -fsSL -o "$TMP/uninstall.sh" \
  "https://github.com/trycua/cua/releases/download/cua-driver-rs-v0.56.8/uninstall.sh"
/bin/bash "$TMP/uninstall.sh"
