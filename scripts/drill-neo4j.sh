#!/usr/bin/env bash
# Graph-restore drill (Definition of done: "the graph can be rebuilt from Drive"). The graph is derived data
# (ADR 0001): empty it, rebuild it from Drive, and prove nothing was lost.
#   scripts/drill-neo4j.sh --dry-run          print the plan, change nothing
#   scripts/drill-neo4j.sh --yes [options]    run it (the brain is read-degraded for the length of a rebuild)
# Options: --tolerance-pct P  allowed shrink of notes/links/embedded (default 0 = exact; use ~2 if Drive is being edited)
#          --skip-neo4j-restart  do not restart Neo4j first   --embed-wait-s N  how long to wait for re-embedding (default 900)
# Steps: 1 record counts, 1b Drive credentials preflight (`brain auth --check`: loads the key / refreshes the token; it does
#        NOT read the folder) · 2 restart Neo4j (the store survives a restart) · 3 stop the indexer (prod.sh requires it)
#        · 4 `brain wipe --yes` (brain's own clear_all: only brain-owned labels, NEVER files) · 5 `brain rebuild`
#        · 6 start the indexer · 7 wait for embeddings · 8 compare. The indexer is ALWAYS started again on exit.
# Evidence: every real run writes $DRILL_EVIDENCE_DIR/drill-neo4j-<UTC time>.txt (first line `RESULT: PASS|FAIL`;
# default dir <AGENT_INFRA_DATA>/drills); scripts/dod-check.sh reads the newest one.
# Env overrides (tests): PROD_SH, LAUNCHCTL, AGENTS_DIR, POLL_S, NEO4J_WAIT_S, DRILL_EVIDENCE_DIR.
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd -P)"
LIB="$HERE/drill_lib.py"
PROD_SH="${PROD_SH:-$HERE/prod.sh}"
LAUNCHCTL="${LAUNCHCTL:-launchctl}"
AGENTS_DIR="${AGENTS_DIR:-${AGENT_INFRA_AGENTS:-$HOME/Library/LaunchAgents}}"
EVIDENCE_DIR="${DRILL_EVIDENCE_DIR:-${AGENT_INFRA_DATA:-$HOME/Library/Application Support/agent-infra}/drills}"
POLL_S="${POLL_S:-10}"
NEO4J_WAIT_S="${NEO4J_WAIT_S:-120}"
UID_="$(id -u)"
INDEXER=com.agent-infra.brain-indexer
dry=0; yes=0; tol=0; skip_restart=0; embed_wait=900
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) dry=1 ;; --yes) yes=1 ;; --skip-neo4j-restart) skip_restart=1 ;;
    --tolerance-pct) tol="${2:?--tolerance-pct needs a number}"; shift ;;
    --embed-wait-s) embed_wait="${2:?--embed-wait-s needs a number}"; shift ;;
    -h|--help) sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "drill-neo4j: unknown option $1" >&2; exit 2 ;;
  esac; shift
done

if [ "$dry" = 1 ]; then
  cat <<PLAN
drill-neo4j PLAN (nothing is changed by --dry-run):
  1. $PROD_SH brain counts                       -> BEFORE {notes, links, embedded, suggested}
  1b. $PROD_SH brain auth --check                -> the Drive credentials must work BEFORE anything is wiped (nothing changed if not)
  2. launchctl kickstart -k gui/\$UID/com.agent-infra.neo4j -> wait up to ${NEO4J_WAIT_S}s for bolt AND the same counts (one more kickstart before FAIL)$( [ "$skip_restart" = 1 ] && echo " (SKIPPED by --skip-neo4j-restart)")
  3. $LAUNCHCTL bootout gui/$UID_/$INDEXER       -> prod.sh refuses a rebuild while the indexer runs
  4. $PROD_SH brain wipe --yes                   -> brain's clear_all (brain-owned labels only; no files are deleted); counts must be 0
  5. $PROD_SH brain rebuild                      -> re-crawl Drive, recreate the graph
  6. $LAUNCHCTL bootstrap gui/$UID_ $AGENTS_DIR/$INDEXER.plist  (also done on ANY exit)
  7. wait up to ${embed_wait}s for embedded >= BEFORE (tolerance ${tol}%)
  8. scripts/drill_lib.py compare BEFORE AFTER   -> PASS/FAIL table (exit 0/1)
PLAN
  exit 0
fi
[ "$yes" = 1 ] || { echo "drill-neo4j: this empties and rebuilds the graph. Rerun with --yes (or --dry-run to see the plan)." >&2; exit 2; }

TMP="$(mktemp -d "${TMPDIR:-/tmp}/drill-neo4j.XXXXXX")"
stopped_indexer=0
restore_indexer() {
  if [ "$stopped_indexer" = 1 ]; then
    "$LAUNCHCTL" bootstrap "gui/$UID_" "$AGENTS_DIR/$INDEXER.plist" >/dev/null 2>&1 && echo ">> indexer started again" || echo ">> WARNING: could not bootstrap the indexer: scripts/prod.sh restart brain-indexer" >&2
    stopped_indexer=0
  fi
}
trap 'restore_indexer; rm -rf "$TMP"' EXIT
fail() { echo "drill-neo4j: FAIL: $*" >&2; exit 1; }

counts() { local out; out="$("$PROD_SH" brain counts 2>/dev/null)" || return 1; printf '%s\n' "$out" | tail -n 1; }  # fails when brain/Neo4j do

echo ">> 1. counts before"
counts >"$TMP/before.json"
python3 - "$TMP/before.json" <<'PY' || fail "cannot read the graph counts (is Neo4j up and brain configured? scripts/prod.sh status)"
import json, sys
c = json.load(open(sys.argv[1])); assert c["notes"] > 0, "the graph is empty: nothing to restore from"; print(c)
PY

# Preflight (eng2 S4): the wipe is only safe if the rebuild can work. `brain auth --check` loads the Drive credentials
# (service account key or refreshed OAuth token); if they are missing/expired the graph could not be refilled
# unattended (`brain auth` is a human step). Nothing has been changed yet.
echo ">> 1b. preflight: Drive credentials"
"$PROD_SH" brain auth --check >"$TMP/auth.out" 2>&1 || fail "the Drive credentials do not work (brain auth --check: $(tail -n 1 "$TMP/auth.out" | cut -c1-160)). Nothing was changed: fix them first (NU), a wipe could not be rebuilt."

NEO4J_LABEL=com.agent-infra.neo4j
if [ "$skip_restart" = 0 ]; then
  echo ">> 2. restart Neo4j (launchctl kickstart -k: atomic, our KeepAlive agent; never brew services restart)"
  "$LAUNCHCTL" print "gui/$UID_/$NEO4J_LABEL" >/dev/null 2>&1 || fail "Neo4j is not under $NEO4J_LABEL (run integrations/launchd/install-neo4j-agent.sh first). Nothing was changed."
  back=0
  for attempt in 1 2; do  # one more kickstart before FAIL: a restart that does not come back is the failure this drill exists to catch
    "$LAUNCHCTL" kickstart -k "gui/$UID_/$NEO4J_LABEL" || echo "   kickstart attempt $attempt returned non-zero" >&2
    deadline=$((SECONDS + NEO4J_WAIT_S)); ok=0  # wall-clock, so a fractional POLL_S (tests) is fine
    while true; do
      if counts >"$TMP/mid.json" && python3 "$LIB" compare --quiet "$TMP/before.json" "$TMP/mid.json"; then ok=1; break; fi
      [ "$SECONDS" -lt "$deadline" ] || break
      sleep "$POLL_S"
    done
    if [ "$ok" = 1 ]; then back=1; break; fi
    echo "   Neo4j did not come back with the same data within ${NEO4J_WAIT_S}s (attempt $attempt of 2)" >&2
  done
  [ "$back" = 1 ] || fail "Neo4j did not come back with the same data after two kickstarts (see ~/Library/Logs/agent-infra/neo4j.log)"
  echo "   Neo4j is back with the same data"
fi

echo ">> 3. stop the indexer"
if "$LAUNCHCTL" print "gui/$UID_/$INDEXER" >/dev/null 2>&1; then
  "$LAUNCHCTL" bootout "gui/$UID_/$INDEXER" || fail "could not stop the indexer"
  stopped_indexer=1
else
  echo "   (not loaded)"
fi

echo ">> 4. wipe the graph (brain's own code path)"
"$PROD_SH" brain wipe --yes || fail "brain wipe"
counts >"$TMP/wiped.json" || fail "counts after wipe"
python3 - "$TMP/wiped.json" <<'PY' || fail "the graph is not empty after the wipe"
import json, sys
c = json.load(open(sys.argv[1])); assert c["notes"] == 0 and c["links"] == 0, c; print("   wiped:", c)
PY

echo ">> 5. rebuild from Drive"
"$PROD_SH" brain rebuild || fail "brain rebuild"
counts >"$TMP/rebuilt.json" || fail "counts after rebuild"

echo ">> 6. start the indexer"
restore_indexer

echo ">> 7. wait for embeddings (up to ${embed_wait}s)"
waited=0
cp "$TMP/rebuilt.json" "$TMP/after.json"
until python3 "$LIB" compare --quiet --tolerance-pct "$tol" "$TMP/before.json" "$TMP/after.json"; do
  [ "$waited" -lt "$embed_wait" ] || break
  sleep "$POLL_S"; waited=$((waited + POLL_S))
  counts >"$TMP/after.json" || cp "$TMP/rebuilt.json" "$TMP/after.json"
done

echo ">> 8. compare"
python3 "$LIB" compare --tolerance-pct "$tol" "$TMP/before.json" "$TMP/after.json" | tee "$TMP/table.txt"
rc=${PIPESTATUS[0]}
python3 "$LIB" evidence "$EVIDENCE_DIR" drill-neo4j "$rc" "$TMP/table.txt" || echo "drill-neo4j: WARNING could not write the evidence file" >&2
[ "$rc" = 0 ] && echo "drill-neo4j: PASS (the graph was rebuilt from Drive)" || echo "drill-neo4j: FAIL (see the table; the graph is whatever the rebuild produced: to retry: bootout the indexer first (launchctl bootout gui/$UID_/$INDEXER), then scripts/prod.sh brain rebuild, then start it)" >&2
exit "$rc"
