#!/usr/bin/env bash
# Run the hub natively (no Docker): the current default on the Mini (NU-2).
#   scripts/hub-dev.sh            start the hub on 127.0.0.1:8700 (first run initialises the db
#                                 and prints the `ayman` admin token ONCE: copy it)
#   scripts/hub-dev.sh agent ID   create a permanent agent and print its token once, e.g.
#                                 scripts/hub-dev.sh agent cc-mini-a --kind claude_code --machine mini
# Config: HUB_* env vars or a .env file in the repo root (see .env.example).
set -euo pipefail
cd "$(dirname "$0")/.."

if [ -f .env ]; then set -a; . ./.env; set +a; fi
DB="${HUB_DB_PATH:-data/hub.db}"
PORT="${HUB_PORT:-8700}"

command -v uv >/dev/null || { echo "uv not found: brew install uv" >&2; exit 1; }
uv sync --frozen >/dev/null

if [ "${1:-}" = "agent" ]; then
  shift
  exec uv run python -m hub agent create "$@"
fi

mkdir -p "$(dirname "$DB")"
if [ ! -f "$DB" ]; then
  echo ">> first run: initialising $DB (save the token below, it is shown once)" >&2
  uv run python -m hub init
fi

echo ">> hub on http://127.0.0.1:${PORT}  (db: $DB)  Ctrl-C to stop" >&2
# Literal loopback host: never bind anything else (CLAUDE.md).
exec uv run uvicorn hub.app:app --host 127.0.0.1 --port "$PORT"
