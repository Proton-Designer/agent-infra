#!/usr/bin/env bash
# Backup restore drill (TASK-060): proves the newest hub.db backup restores. READ-ONLY on production (works on a temp copy).
#   scripts/drill-backup.sh [--yes] [--dry-run] [--max-age-h N]
# Details and checks: scripts/drill_backup.py. Evidence: <data>/drills/drill-backup-<UTC>.txt (dod-check reads it).
# Env (tests): PYTHON (default `uv run --frozen --no-dev python`), AGENT_INFRA_DATA, HUB_DB_PATH, DRILL_EVIDENCE_DIR.
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd -P)"
cd "$HERE/.."
if [ -n "${PYTHON:-}" ]; then exec "$PYTHON" "$HERE/drill_backup.py" "$@"; fi
command -v uv >/dev/null || { echo "drill-backup: uv not found" >&2; exit 2; }
exec uv run --frozen --no-dev python "$HERE/drill_backup.py" "$@"
