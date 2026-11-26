#!/usr/bin/env bash
# The final proof of the v2 work, to run on the merged main (W2): everything on throwaway copies, numbers into one folder.
#   scripts/final-proof.sh <absolute out directory>
#     1. staging-smoke --brain --brain-writes (every v2 flag on; needs Docker and the Neo4j password FILE)
#     2. token_replay hub (a read-only backup of the production hub.db, deleted afterwards) and brain (live graph, read only)
#     3. wake_latency (throwaway hub, scripted agents)
# Nothing here writes to production or to Drive. Each part runs even if an earlier one fails; the exit code says if any did.
set -uo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
case "${1:-}" in
  -h|--help|"") echo "usage: $0 <absolute out directory>"; [ -n "${1:-}" ] && exit 0 || exit 2 ;;
  /*) OUT="$1" ;;
  *) echo "usage: $0 <absolute out directory>" >&2; exit 2 ;;
esac
PY="$REPO/.venv/bin/python"
[ -x "$PY" ] || { echo "run 'uv sync' in $REPO first" >&2; exit 2; }
DATA="${AGENT_INFRA_DATA:-$HOME/Library/Application Support/agent-infra}"
QUESTIONS="${STAGING_QUESTIONS:-$HOME/dev/agent-infra/data/brain-eval/questions.draft.yaml}"
mkdir -p "$OUT"
T="$(mktemp -d "${TMPDIR:-/tmp}/agent-infra-final.XXXXXX")"; chmod 700 "$T"
trap 'rm -rf "$T"' EXIT INT TERM
failed=()

echo "== staging smoke ($(git -C "$REPO" rev-parse --short HEAD))"
"$REPO/scripts/staging-smoke.sh" --brain --brain-writes --out "$OUT/staging.md" >"$OUT/staging.log" 2>&1 || failed+=(staging)
grep -E "^PASS [0-9]|\| FAIL \|" "$OUT/staging.md" 2>/dev/null | cut -c1-200

echo "== token replay: hub"
if (umask 077; sqlite3 "file:$(printf %s "$DATA/hub/hub.db" | sed 's/ /%20/g')?mode=ro" ".backup $T/hub.db"); then
  PYTHONPATH="$REPO" "$PY" "$REPO/scripts/token_replay.py" hub --db "$T/hub.db" --out "$OUT" >"$OUT/replay.log" 2>&1 || failed+=(replay-hub)
  grep -E "^ALL recipients|^agents that read|^days where" "$OUT/hub.txt" 2>/dev/null
else
  failed+=(replay-hub)
fi

echo "== token replay: brain (live graph, read only)"
if [ -f "$QUESTIONS" ]; then
  (cd "$T" && BRAIN_NEO4J_PASSWORD_FILE="$DATA/secrets/neo4j_password" PYTHONPATH="$REPO" "$PY" "$REPO/scripts/token_replay.py" \
    brain --questions "$QUESTIONS" --out "$OUT") >"$OUT/replay-brain.log" 2>&1 || failed+=(replay-brain)
  grep -E "^(search|read) |^reads that failed" "$OUT/brain.txt" 2>/dev/null
else
  failed+=(replay-brain)
fi

echo "== wake latency"
if [ -f "$REPO/scripts/wake_latency.py" ]; then
  PYTHONPATH="$REPO" "$PY" "$REPO/scripts/wake_latency.py" --out "$OUT/wake.md" >"$OUT/wake.log" 2>&1 || failed+=(wake)
  cat "$OUT/wake.md" 2>/dev/null | head -30
else
  echo "scripts/wake_latency.py is not on this branch (W2-9 not merged)"; failed+=(wake)
fi

if [ ${#failed[@]} -gt 0 ]; then echo "FAILED: ${failed[*]}"; exit 1; fi
echo "all parts ran; results in $OUT"
