#!/bin/bash
# Install Hammerspoon (pinned, signature-checked) and the curtain config.
# You still: switch on Hammerspoon under Privacy & Security → Accessibility,
# then run set-passphrase.sh.
set -euo pipefail

VERSION="1.1.1"
ZIP_SHA256="11bb1c90faf5427f37c7bd4fe7eab9774ae43e1d5cb020c5b3088dac32849efa"
TEAM_ID="VQCYSNZB89"
APP="/Applications/Hammerspoon.app"
REPO_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"

TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
if [[ ! -d "$APP" ]]; then
  curl -fsSL -o "$TMP/hs.zip" "https://github.com/Hammerspoon/hammerspoon/releases/download/${VERSION}/Hammerspoon-${VERSION}.zip"
  [[ "$(shasum -a 256 "$TMP/hs.zip" | awk '{print $1}')" == "$ZIP_SHA256" ]] || { echo "checksum mismatch"; exit 1; }
  ditto -x -k "$TMP/hs.zip" "$TMP"
  codesign --verify --deep --strict "$TMP/Hammerspoon.app"
  codesign -dv "$TMP/Hammerspoon.app" 2>&1 | grep -q "TeamIdentifier=${TEAM_ID}" || { echo "unexpected signer"; exit 1; }
  spctl -a -t exec "$TMP/Hammerspoon.app"
  ditto "$TMP/Hammerspoon.app" "$APP"
fi

mkdir -p "$HOME/.hammerspoon" "$HOME/.config/agent-infra" "$HOME/.local/bin"
chmod 700 "$HOME/.config/agent-infra"
INIT="$HOME/.hammerspoon/init.lua"
# An init.lua that already loads the curtain may carry other modules: keep it.
if [[ -e "$INIT" ]] && grep -q 'require("curtain")' "$INIT"; then
  echo "Kept $INIT (it already loads the curtain)."
else
  [[ -e "$INIT" ]] && cp "$INIT" "$INIT.bak.$(date +%s)"
  sed "s#__REPO__#${REPO_DIR}#" "$REPO_DIR/mac-control/curtain/hammerspoon-init.lua" > "$INIT"
fi
chmod +x "$REPO_DIR/mac-control/curtain/curtain" "$REPO_DIR/mac-control/curtain/set-passphrase.sh"
ln -sfn "$REPO_DIR/mac-control/curtain/curtain" "$HOME/.local/bin/curtain"

# Screen saver off (it would engage the lock screen). Display sleep is held off by Hammerspoon.
defaults -currentHost write com.apple.screensaver idleTime -int 0

open -g "$APP"
echo "Installed. Next: Accessibility → Hammerspoon ON, then run set-passphrase.sh."
