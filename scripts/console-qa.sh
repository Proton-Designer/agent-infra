#!/usr/bin/env bash
# Repeatable browser QA of the Control Center console against a throwaway DEV hub (never prod). Not part of `make check`.
#   scripts/console-qa.sh [--out DIR] [--browser PATH]        (or: make console-qa)
# Needs a Chromium-family browser (Edge/Chrome/Chromium); without one it prints SKIP and exits 0. ~1-2 minutes.
set -euo pipefail
cd "$(dirname "$0")/.."
exec uv run python scripts/console_qa.py "$@"
