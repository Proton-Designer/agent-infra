#!/usr/bin/env bash
# Build AgentHost.app and sign it with the stable local identity. Ayman runs this (it installs an app and uses his keychain).
#   mac-control/agent-host/build.sh                build into ~/Applications and sign
#   mac-control/agent-host/build.sh --out DIR --adhoc    a throwaway build (tests): ad-hoc signed, grants would NOT survive rebuilds
# The identity is a self-signed "Code Signing" certificate made ONCE by hand (this script never creates keys or certificates):
#   Keychain Access > Certificate Assistant > Create a Certificate… > Name: AgentHost Local Signing,
#   Identity Type: Self Signed Root, Certificate Type: Code Signing.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd -P)"
identity="${AGENT_HOST_IDENTITY:-AgentHost Local Signing}"
out="$HOME/Applications"; adhoc=0
while [ $# -gt 0 ]; do
  case "$1" in
    --out) out="$2"; shift 2 ;;
    --adhoc) adhoc=1; shift ;;
    *) echo "usage: build.sh [--out DIR] [--adhoc]" >&2; exit 2 ;;
  esac
done
if [ "$adhoc" = 1 ]; then
  [ "$out" != "$HOME/Applications" ] || { echo "--adhoc is for throwaway builds: give --out" >&2; exit 2; }
  sign="-"
else
  security find-identity -p codesigning 2>/dev/null | grep -qF "\"$identity\"" || {
    echo "NEEDS USER: no code-signing identity \"$identity\" in the keychain. Create it once (see the top of this file), then rerun." >&2
    exit 3
  }
  sign="$identity"
fi
app="$out/AgentHost.app"
mkdir -p "$app/Contents/MacOS"
cp "$here/Info.plist" "$app/Contents/Info.plist"
swiftc -O -o "$app/Contents/MacOS/AgentHost" "$here/AgentHost.swift"
codesign --force --sign "$sign" --identifier local.agent-infra.agent-host "$app"
codesign --verify --strict "$app"
echo "built $app"
