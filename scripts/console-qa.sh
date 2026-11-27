#!/usr/bin/env bash
# Repeatable browser QA of the Control Center console against a throwaway DEV hub (never prod). Not part of `make check`.
#   scripts/console-qa.sh [--out DIR] [--browser PATH] [--theme light|dark]        (or: make console-qa)
# Needs a Chromium-family browser (Edge/Chrome/Chromium); without one it prints SKIP and exits 0. ~1-2 minutes.
# The project's python is resolved first and then EXEC'd: `exec uv run python ...` would leave `uv` as the parent, and a SIGTERM
# to that parent orphaned the dev hub, the browser and the temp dir (TASK-083). Now this process IS the python, so a signal to
# it runs the script's own teardown. (Killing `make` itself still only signals make; kill this script's pid.)
set -euo pipefail
cd "$(dirname "$0")/.."
PY="$(uv run python -c 'import sys; print(sys.executable)')"
exec "$PY" scripts/console_qa.py "$@"
