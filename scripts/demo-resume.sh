#!/usr/bin/env bash
# Phase 3b live proof: a closed Claude Code session is resumed by hub-node when it is DMed. Run ON THE MINI.
#   HUB_TOKEN_ADMIN=... scripts/demo-resume.sh [--keep] [--close kill|window] [--timeout-s 180]
# Without HUB_TOKEN_ADMIN it reads the Keychain item agent-hub-admin (account ayman). Needs the hub, hub-node and the
# agent-hub plugin (with the launcher token in the Keychain). Spends TWO short Claude Code turns. Takes ~3-6 minutes
# (it waits for the hub to stop counting the closed session as listening, then for the resumed run's reply).
set -euo pipefail
cd "$(dirname "$0")/.."
if [ -z "${HUB_TOKEN_ADMIN:-}" ]; then
  HUB_TOKEN_ADMIN="$(security find-generic-password -a ayman -s agent-hub-admin -w 2>/dev/null || true)"
  export HUB_TOKEN_ADMIN
fi
[ -n "${HUB_TOKEN_ADMIN:-}" ] || { echo "set HUB_TOKEN_ADMIN (or Keychain item agent-hub-admin, account ayman)" >&2; exit 2; }
exec uv run python scripts/demo_resume.py "$@"
