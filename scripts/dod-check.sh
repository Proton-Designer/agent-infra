#!/usr/bin/env bash
# Definition-of-done checker: one table, evidence per line (docs/60-build-plan.md). READ-ONLY. Stdlib python only.
#   scripts/dod-check.sh [--json] [--live] [--db PATH] [--skip ID,ID] ...   (see `scripts/dod_check.py --help`)
# Exit 0 = nothing red, 1 = something red, 2 = usage error. Never prints tokens or secrets.
set -euo pipefail
exec python3 "$(cd "$(dirname "$0")" && pwd -P)/dod_check.py" "$@"
