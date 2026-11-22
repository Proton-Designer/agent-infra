#!/usr/bin/env bash
# Run the brain natively (no Docker): the current default on the Mini (NU-2).
#   scripts/brain-dev.sh auth [--no-browser]   Google consent (needs Ayman at a browser; NU-7)
#   scripts/brain-dev.sh auth --check          verify the saved credentials
#   scripts/brain-dev.sh run                   indexer loop + GET /healthz on 127.0.0.1:8711
#   scripts/brain-dev.sh mcp                   brain-mcp on 127.0.0.1:8710 (/mcp, /healthz)
#   scripts/brain-dev.sh rebuild               drop the graph and indexer state, re-crawl Drive
#   scripts/brain-dev.sh status                local view: config, credentials, indexer state
#   scripts/brain-dev.sh neo4j                 is the native Neo4j (brew services) reachable?
# Config: BRAIN_*/NEO4J_* variables or the .env in the repo root (see .env.example).
set -euo pipefail
cd "$(dirname "$0")/.."

if [ -f .env ]; then set -a; . ./.env; set +a; fi
command -v uv >/dev/null || { echo "uv not found: brew install uv" >&2; exit 1; }
uv sync --frozen >/dev/null

cmd="${1:-}"
[ $# -gt 0 ] && shift
case "$cmd" in
  auth | run | rebuild | status)
    exec uv run python -m brain "$cmd" "$@"
    ;;
  mcp)
    # Literal loopback host: never bind anything else (CLAUDE.md).
    exec uv run uvicorn --factory brain.mcp.__main__:build --host 127.0.0.1 --port "${BRAIN_PORT:-8710}"
    ;;
  neo4j)
    exec uv run python - <<'PY'
import os, pathlib, sys
from neo4j import GraphDatabase
uri = os.environ.get("BRAIN_NEO4J_URI", "bolt://127.0.0.1:7687")
user = os.environ.get("BRAIN_NEO4J_USER", "neo4j")
pw_file = os.environ.get("BRAIN_NEO4J_PASSWORD_FILE")
pw = pathlib.Path(pw_file).expanduser().read_text().strip() if pw_file else os.environ.get("BRAIN_NEO4J_PASSWORD", "")
try:
    with GraphDatabase.driver(uri, auth=(user, pw)) as d:
        d.verify_connectivity()
    print(f"neo4j reachable at {uri}")
except Exception as e:  # report the class only: messages can echo connection details
    print(f"neo4j NOT reachable at {uri}: {type(e).__name__}", file=sys.stderr)
    sys.exit(1)
PY
    ;;
  *)
    sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//'
    exit 2
    ;;
esac
