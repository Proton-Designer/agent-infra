#!/bin/bash
# Check that Cua Driver is installed, signed, permitted, and can see the desktop.
# Read-only: changes nothing except starting the CuaDriver daemon if it isn't running.
set -uo pipefail

BIN="$HOME/.local/bin/cua-driver"
APP="/Applications/CuaDriver.app"

echo "--- version";      "$BIN" --version
echo "--- signature";    codesign -dv "$APP" 2>&1 | grep -E 'Authority=Developer ID Application|TeamIdentifier'
echo "--- permissions";  "$BIN" permissions status
echo "--- daemon";       "$BIN" status
echo "--- telemetry";    "$BIN" telemetry status 2>/dev/null || true
echo "--- doctor";       "$BIN" doctor
echo "--- apps it can reach"; "$BIN" call list_apps | head -40
echo "--- Claude Code registration"; claude mcp get cua-driver 2>&1 | head -10
echo "--- skill link";   ls -l "$HOME/.claude/skills/cua-driver"
