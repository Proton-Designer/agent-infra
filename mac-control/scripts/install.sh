#!/bin/bash
# Install Cua Driver (pinned, verified) and connect it to Claude Code.
#
# What this does, in order:
#   1. Downloads the installer attached to the pinned GitHub release and checks its SHA-256.
#   2. Runs it with the version pinned, telemetry off, and no auto-connect/test/PATH edits.
#      That installer checks the release tarball against the release's SHA256SUMS and
#      verifies CuaDriver.app's code signature, then installs /Applications/CuaDriver.app
#      and ~/.local/bin/cua-driver.
#   3. Re-checks that /Applications/CuaDriver.app is signed by Cua AI's Developer ID
#      (team YCK386LBJ7) and notarized.
#   4. Turns telemetry off persistently.
#   5. Registers the MCP server with Claude Code (user scope) and links the skill pack
#      from this repo into ~/.claude/skills/cua-driver.
#
# It does NOT grant macOS permissions. Run `cua-driver permissions grant` afterwards and
# flip the two switches in System Settings yourself.
#
# Usage: bash mac-control/scripts/install.sh
set -euo pipefail

VERSION="0.56.8"
TAG="cua-driver-rs-v${VERSION}"
INSTALLER_SHA256="eb0972c2ac6f22c9c3bb6498e7b2c5585adfa3ad9c6a0d99094883cd7520446c"
TEAM_ID="YCK386LBJ7"
APP="/Applications/CuaDriver.app"
BIN="$HOME/.local/bin/cua-driver"

REPO_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
SKILL_SRC="$REPO_DIR/mac-control/skills/cua-driver"
SKILL_DST="$HOME/.claude/skills/cua-driver"

log() { printf '==> %s\n' "$*"; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }

[[ "$(uname -s)" == "Darwin" ]] || die "macOS only"
[[ "$(uname -m)" == "arm64" ]] || die "expected Apple Silicon"

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

log "Downloading the installer for $TAG"
curl -fsSL -o "$TMP/_install-rust.sh" \
  "https://github.com/trycua/cua/releases/download/${TAG}/_install-rust.sh"
GOT="$(shasum -a 256 "$TMP/_install-rust.sh" | awk '{print $1}')"
[[ "$GOT" == "$INSTALLER_SHA256" ]] || die "installer checksum mismatch: $GOT"

log "Running the installer (version pinned, telemetry off)"
CUA_DRIVER_RS_VERSION="$VERSION" \
CUA_DRIVER_RS_TELEMETRY_ENABLED=0 \
CUA_TELEMETRY_ENABLED=0 \
CUA_DRIVER_NO_CONNECT=1 \
CUA_DRIVER_NO_TEST=1 \
  /bin/bash "$TMP/_install-rust.sh" --no-connect --no-test --no-modify-path

log "Verifying $APP"
[[ -d "$APP" ]] || die "$APP missing after install"
codesign --verify --deep --strict "$APP" || die "code signature invalid"
codesign -dv "$APP" 2>&1 | grep -q "TeamIdentifier=${TEAM_ID}" || die "unexpected signing team"
spctl -a -t exec "$APP" 2>/dev/null || die "Gatekeeper rejected $APP"
[[ -x "$BIN" ]] || die "$BIN missing after install"
"$BIN" --version

log "Turning telemetry off"
"$BIN" telemetry disable || true

log "Registering the MCP server with Claude Code (user scope)"
if command -v claude >/dev/null 2>&1; then
  claude mcp remove --scope user cua-driver >/dev/null 2>&1 || true
  claude mcp add --scope user cua-driver -- "$BIN" mcp
else
  echo "claude CLI not on PATH; register later with:"
  echo "  claude mcp add --scope user cua-driver -- $BIN mcp"
fi

log "Linking the skill pack into ~/.claude/skills"
mkdir -p "$HOME/.claude/skills"
if [[ -e "$SKILL_DST" && ! -L "$SKILL_DST" ]]; then
  echo "skip: $SKILL_DST exists and is not a symlink; leaving it alone"
else
  ln -sfn "$SKILL_SRC" "$SKILL_DST"
fi

log "Applying the speed tuning (LaunchAgent throttle, macctl)"
bash "$REPO_DIR/mac-control/scripts/apply-tuning.sh"

cat <<EOF

Installed Cua Driver $VERSION.

Next (you, at the Mac): run
  cua-driver permissions grant
and switch on CuaDriver under Privacy & Security for Accessibility and
Screen & System Audio Recording. Then check with:
  bash $REPO_DIR/mac-control/scripts/verify.sh
Restart Claude Code so it loads the cua-driver MCP server.
EOF
