#!/usr/bin/env bash
# Keeps Claude Code transcripts for a year (cleanupPeriodDays; the default deletes them after about a month) in the CURRENT
# account's settings (CLAUDE_CONFIG_DIR, else ~/.claude). Called by the setup scripts (ADR 0009). Idempotent: a longer value is
# kept, other settings are untouched, a file that is not a JSON object is left alone. `--dry-run` changes nothing.
set -euo pipefail

DAYS=365
dir="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
f="$dir/settings.json"
if ! command -v jq >/dev/null 2>&1; then
  echo "skipped transcript retention: jq not found. Add \"cleanupPeriodDays\": $DAYS to $f by hand."; exit 0
fi
cur='{}'
if [ -s "$f" ]; then
  if ! jq -e 'type == "object"' "$f" >/dev/null 2>&1; then echo "skipped transcript retention: $f is not a JSON object (left as it is)."; exit 0; fi
  cur="$(cat "$f")"
fi
if jq -e --argjson d "$DAYS" '(.cleanupPeriodDays | type) == "number" and .cleanupPeriodDays >= $d' <<<"$cur" >/dev/null; then
  echo "ok      transcripts already kept $(jq -r .cleanupPeriodDays <<<"$cur") days ($f)"; exit 0
fi
if [ "${1:-}" = "--dry-run" ]; then echo "[dry-run] would set cleanupPeriodDays=$DAYS in $f"; exit 0; fi
new="$(jq --argjson d "$DAYS" '.cleanupPeriodDays = $d' <<<"$cur")"
mkdir -p "$dir"
printf '%s\n' "$new" >"$f" # written in place: a symlinked or 0600 file stays one
echo "set     cleanupPeriodDays=$DAYS in $f"
