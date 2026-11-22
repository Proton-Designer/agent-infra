#!/usr/bin/env bash
# "Outside test": run ON THE MACBOOK (Tailscale connected) to prove the whole channel end to end.
#   scripts/outside-test.sh [--hub https://mini.tail497910.ts.net:8443] [--skip-worker] [--skip-spectre] [--node]
# Reads the hub token from the MacBook Keychain (item agent-hub-launcher, account macbook: the one setup-macbook.sh stores)
# and hands it to the checker through the environment; it is never printed and never on a command line.
# Prints a PASS/FAIL table. Exit 0 = everything passed, 1 = a check failed, 2 = setup problem. See docs/runbooks/macbook.md.
set -euo pipefail
cd "$(dirname "$0")/.."
MACHINE="${HUB_MACHINE:-macbook}"
if [ -z "${HUB_TOKEN_OUTSIDE:-}" ]; then
  HUB_TOKEN_OUTSIDE="$(security find-generic-password -a "$MACHINE" -s agent-hub-launcher -w 2>/dev/null || true)"
fi
[ -n "$HUB_TOKEN_OUTSIDE" ] || { echo "no token: Keychain item agent-hub-launcher/$MACHINE is missing. Run scripts/setup-macbook.sh first." >&2; exit 2; }
export HUB_TOKEN_OUTSIDE
exec uv run python scripts/outside_test.py "$@"
