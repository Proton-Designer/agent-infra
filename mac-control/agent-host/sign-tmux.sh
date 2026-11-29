#!/usr/bin/env bash
# FALLBACK, only if macOS still asks as "tmux" under AgentHost: sign the installed tmux with the same stable identity, so a grant
# survives tmux upgrades. Run again after every `brew upgrade tmux` (it does nothing when already signed). Ayman runs it.
set -euo pipefail
identity="${AGENT_HOST_IDENTITY:-AgentHost Local Signing}"
bin="$(command -v tmux)" || { echo "tmux not found" >&2; exit 3; }
bin="$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$bin")"
if codesign -dvv "$bin" 2>&1 | grep -qF "Authority=$identity"; then echo "ok      $bin already signed with $identity"; exit 0; fi
security find-identity -p codesigning 2>/dev/null | grep -qF "\"$identity\"" || {
  echo "NEEDS USER: no code-signing identity \"$identity\" (see mac-control/agent-host/build.sh)" >&2; exit 3; }
if [ "${1:-}" = "--dry-run" ]; then echo "[dry-run] would sign $bin with $identity"; exit 0; fi
chmod u+w "$bin"
codesign --force --sign "$identity" --identifier local.agent-infra.tmux "$bin"
echo "signed  $bin with $identity (running tmux servers keep the old signature until restarted)"
