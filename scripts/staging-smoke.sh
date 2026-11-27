#!/usr/bin/env bash
# Staging smoke test (TASK-240): a THROWAWAY hub on a copy of the production database with every new flag on, scripted scenarios,
# a PASS/FAIL table, then everything is killed and the copy deleted. Never touches production processes or ports.
#
#   scripts/staging-smoke.sh [--out report.md] [--brain] [--brain-writes] [--keep]
#     --brain   also start a second brain-mcp, read-only, against the live Neo4j and run the search eval (needs the Neo4j
#               password FILE; its path is passed to those two processes only and it is never read or printed here)
#     --brain-writes  the Brain write paths (W2-8): indexer, brain-mcp, brain_write, nightly and the console, against a FAKE
#               Drive and a scratch Neo4j container (needs Docker). No Google call, nothing of the live Brain.
#     --rules   run the rules proof (scripts/rules_proof.py, see scripts/rules-proof.sh) instead of the smoke scenarios
#     --keep    keep the scratch directory (it holds a copy of real data: delete it yourself)
#
# Safety: the copy is opened only after every wake is removed and every token revoked, the hub runs with an empty environment
# (no Keychain, no site settings, no bridges, no public endpoint, wakes off) and binds 127.0.0.1 on a free port.
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
OUT=""; BRAIN=0; WRITES=0; KEEP=0; SCENARIOS=staging_smoke.py
while [ $# -gt 0 ]; do
  case "$1" in
    --out) OUT="$2"; shift 2 ;;
    --brain) BRAIN=1; shift ;;
    --brain-writes) WRITES=1; shift ;;
    --keep) KEEP=1; shift ;;
    --rules) SCENARIOS=rules_proof.py; shift ;;
    -h|--help) echo "usage: $0 [--out report.md] [--brain] [--brain-writes] [--keep]  (throwaway hub on a copy of the database)"; exit 0 ;;
    *) echo "usage: $0 [--out report.md] [--brain] [--brain-writes] [--keep]" >&2; exit 2 ;;
  esac
done
PY="$REPO/.venv/bin/python"
[ -x "$PY" ] || { echo "run 'uv sync' in $REPO first" >&2; exit 2; }
DATA="${AGENT_INFRA_DATA:-$HOME/Library/Application Support/agent-infra}"
PROD_DB="${STAGING_SOURCE_DB:-$DATA/hub/hub.db}"
NEO4J_PW="$DATA/secrets/neo4j_password"
QUESTIONS="${STAGING_QUESTIONS:-$HOME/dev/agent-infra/data/brain-eval/questions.draft.yaml}"
S="$(mktemp -d "${TMPDIR:-/tmp}/agent-infra-staging.XXXXXX")"; chmod 700 "$S"
HUB_PID=""; BRAIN_PID=""
cleanup() {
  [ -n "$BRAIN_PID" ] && kill "$BRAIN_PID" 2>/dev/null || true
  [ -n "$HUB_PID" ] && kill "$HUB_PID" 2>/dev/null || true
  wait 2>/dev/null || true
  if [ "$KEEP" = 1 ]; then echo "kept: $S (it holds a copy of real data)"; else rm -rf "$S"; fi
}
trap cleanup EXIT INT TERM

free_port() { "$PY" -c 'import socket;s=socket.socket();s.bind(("127.0.0.1",0));print(s.getsockname()[1])'; }
HUB_PORT="$(free_port)"; BRAIN_PORT="$(free_port)"; WRITES_PORT="$(free_port)"
for p in "$HUB_PORT" "$BRAIN_PORT" "$WRITES_PORT"; do case "$p" in 8700|8710|8711|8720) echo "drew a production port, run again" >&2; exit 2 ;; esac; done

if [ -f "$PROD_DB" ]; then
  sqlite3 "file:${PROD_DB// /%20}?mode=ro" ".backup $S/hub.db"; SOURCE="copy of the production database"
else
  SOURCE="fresh database (no production database found)"
fi
chmod 600 "$S"/hub.db 2>/dev/null || true

# the staging environment: nothing inherited but PATH
base=(env -i "PATH=$PATH" "HOME=$S" "TMPDIR=$S" "PYTHONPATH=$REPO" "LANG=en_US.UTF-8" PYTHONDONTWRITEBYTECODE=1)
flags=(HUB_COMMS_FORMAT=compact HUB_COMMS_V2_CHAINS=1 HUB_COMMS_V2_PAIR_LIMIT=4 HUB_COMMS_V2_SCOPED_WAIT=1 HUB_ADMISSION=1
  HUB_PEEK_HOOK=1 HUB_HOOK_PRESENCE=1 HUB_WAKE_LADDER=1 HUB_HANDOFFS=1 HUB_QUOTA_AWARE=1 HUB_LIBRARIAN_GATE=1
  "HUB_LIBRARIAN_GATE_LOG=$S/gate.json" "HUB_LIBRARIAN_USAGE_FILE=$S/usage-state.json" HUB_DIGEST_AT=00:00
  HUB_LIBRARIAN_UPDATES_SENDER=staging-indexer HUB_LIBRARIAN_CHECK_INTERVAL_S=2
  HUB_ROLES=1 HUB_LEDGER=1 HUB_ASK_OWNER=1 HUB_ATTENTION=1
  HUB_CODEX_APPSERVER=1 HUB_OAUTH_SPLIT_SHARED=1 BRAIN_CASE_CARDS=1 "BRAIN_CARDS_DB=$S/cards.db"
  BRAIN_CARD_ROOMS=team-smoke-cards)
hubenv=("${base[@]}" "HUB_DB_PATH=$S/hub.db" HUB_WAKE_ENABLED=false HUB_PUBLIC_ENABLED=false HUB_LOG_LEVEL=WARNING
  "HUB_BRAIN_SERVICE_TOKEN_FILE=$S/brain_service_token" "HUB_BRAIN_MCP_URL=http://127.0.0.1:$([ "$WRITES" = 1 ] && echo "$WRITES_PORT" || echo "$BRAIN_PORT")" "${flags[@]}")

cd "$S"   # no .env here, so none is read
# init applies the migrations; on a copy that already has an owner it stops there (exit 1), which is fine. Output holds a token: dropped
"${hubenv[@]}" "$PY" -m hub init >/dev/null 2>"$S/init.log" || true
# before anything runs: no agent in the copy can be woken, and no copied token works
"$PY" - "$S/hub.db" <<'PY'
import sqlite3, sys
db = sqlite3.connect(sys.argv[1])
with db:
    db.execute("UPDATE agents SET wake=NULL")
    db.execute("UPDATE tokens SET revoked_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE revoked_at IS NULL")
PY
# brain-mcp's own identity IN THE COPY (auth:introspect), written straight to a 0600 file: never shown
(umask 077; "${hubenv[@]}" "$PY" -m hub agent create "staging-brain-$$" --kind sdk_worker --tier local --scopes auth:introspect 2>"$S/agent.log" \
  | grep -o 'ahk_[A-Za-z0-9_-]*' | tail -1 > "$S/brain_service_token")
[ -s "$S/brain_service_token" ] || { echo "could not create the staging brain identity" >&2; exit 1; }

"${hubenv[@]}" "$PY" -m hub.serve --host 127.0.0.1 --port "$HUB_PORT" >"$S/hub.log" 2>&1 &
HUB_PID=$!

if [ "$BRAIN" = 1 ] && [ -f "$NEO4J_PW" ]; then
  brainenv=("${base[@]}" "BRAIN_NEO4J_PASSWORD_FILE=$NEO4J_PW" "BRAIN_HUB_URL=http://127.0.0.1:$HUB_PORT"
    "BRAIN_SERVICE_TOKEN_FILE=$S/brain_service_token" "BRAIN_STATE_PATH=$S/indexer.db" "BRAIN_USAGE_DB=$S/usage.db"
    "BRAIN_GOOGLE_SA_KEY_FILE=$S/none" "BRAIN_TOKEN_FILE=$S/none" "BRAIN_EVAL_REPORT=$S/eval.json"
    BRAIN_BUDGETS=1 BRAIN_USAGE_LOG=1 BRAIN_SEARCH=hybrid BRAIN_INDEX_NOTE=1 BRAIN_ADMIN_VIEWS=1
    BRAIN_PROPOSALS=1 "BRAIN_PROPOSALS_DB=$S/proposals-live.db" BRAIN_ACE=1 BRAIN_LINK_SUGGEST=1)
  "${brainenv[@]}" "$PY" -m uvicorn --factory brain.mcp.__main__:build --host 127.0.0.1 --port "$BRAIN_PORT" >"$S/brain.log" 2>&1 &
  BRAIN_PID=$!
  # eval config v2 = brain/search.py, which is what BRAIN_SEARCH=hybrid serves (the eval's own 'hybrid' name is v1's default path)
  if [ -f "$QUESTIONS" ]; then
    "${brainenv[@]}" "$PY" -m brain.eval run --config v1 --compare v2 --questions "$QUESTIONS" --out "$S/eval.json" \
      >"$S/eval.log" 2>&1 || echo "eval failed (see the report)"
  fi
fi

# the scratch Neo4j needs the Docker socket; HOME is the scratch folder from here on, so it is passed explicitly
dockerenv=()
if [ "$WRITES" = 1 ]; then
  dockerenv=("DOCKER_HOST=${DOCKER_HOST:-$(docker context inspect --format '{{.Endpoints.docker.Host}}' 2>/dev/null || echo unix:///var/run/docker.sock)}"
    TESTCONTAINERS_DOCKER_SOCKET_OVERRIDE=/var/run/docker.sock)
fi

env -i "PATH=$PATH" "HOME=$S" "PYTHONPATH=$REPO" PYTHONDONTWRITEBYTECODE=1 ${dockerenv[@]+"${dockerenv[@]}"} "$PY" "$REPO/scripts/$SCENARIOS" \
  --repo "$REPO" --scratch "$S" --hub "http://127.0.0.1:$HUB_PORT" --brain "$([ -n "$BRAIN_PID" ] && echo "http://127.0.0.1:$BRAIN_PORT")" \
  --brain-writes "$([ "$WRITES" = 1 ] && echo "http://127.0.0.1:$WRITES_PORT")" \
  --source "$SOURCE" --out "$S/report.md" -- "${hubenv[@]}" && rc=0 || rc=$?
cat "$S/report.md" 2>/dev/null || true
if [ -n "$OUT" ] && [ -f "$S/report.md" ]; then case "$OUT" in /*) cp "$S/report.md" "$OUT" ;; *) cp "$S/report.md" "$REPO/$OUT" ;; esac; fi
if [ "$rc" != 0 ]; then
  for log in hub brain eval; do
    [ -f "$S/$log.log" ] && { echo "--- $log log (errors only)"; grep -E '"level": "(ERROR|CRITICAL)"|Traceback|Error:|ERROR' "$S/$log.log" | cut -c1-200 | tail -8 || true; }
  done
fi
exit "$rc"
