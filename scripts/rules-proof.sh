#!/usr/bin/env bash
# RULES.md "Done when" 2-4, live, on STAGING only: staging-smoke.sh's throwaway hub (a read-only copy of the database, every wake
# removed, every token revoked, loopback, a free port, deleted afterwards) running the python script scripts/rules_proof.py. About 8 minutes,
# most of it waiting for a real schedule to open and close. Never touches production.
#   scripts/rules-proof.sh [--out report.md] [--keep]
exec "$(cd "$(dirname "$0")" && pwd)/staging-smoke.sh" --rules "$@"
