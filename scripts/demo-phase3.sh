#!/usr/bin/env bash
# Phase 3 demo: post a task to #work-queue, watch mini-worker claim it, go busy and complete it; prints PASS/FAIL.
#   HUB_TOKEN_ADMIN=... scripts/demo-phase3.sh [--worker mini-worker] [--timeout-s 300] [--strict]
# Without HUB_TOKEN_ADMIN it reads the Keychain item agent-hub-admin (account ayman) if present. Needs the hub and
# the mini-worker LaunchAgent running (integrations/launchd/install-mini-worker.sh). Spends ONE agent run.
set -euo pipefail
cd "$(dirname "$0")/.."
if [ -z "${HUB_TOKEN_ADMIN:-}" ]; then
  HUB_TOKEN_ADMIN="$(security find-generic-password -a ayman -s agent-hub-admin -w 2>/dev/null || true)"
  export HUB_TOKEN_ADMIN
fi
[ -n "${HUB_TOKEN_ADMIN:-}" ] || { echo "set HUB_TOKEN_ADMIN (or Keychain item agent-hub-admin, account ayman)" >&2; exit 2; }
exec uv run python scripts/demo_phase3.py "$@"
