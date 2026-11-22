#!/usr/bin/env bash
# Production on the Mini, native (no Docker): launchd LaunchAgents for hub, brain-mcp, brain-indexer
# and the nightly backup. Neo4j runs via `brew services` (not managed here).
#   scripts/prod.sh install [--dry-run]   dirs 0700, render plists, load services whose secrets exist
#   scripts/prod.sh uninstall             unload and remove the plists (data and logs are kept)
#   scripts/prod.sh status                launchd state + every /healthz + Neo4j + RAM vs budget
#   scripts/prod.sh restart [service]     kickstart one service (hub|brain-mcp|brain-indexer) or all
#   scripts/prod.sh logs [service]        tail the logs (default: all)
#   scripts/prod.sh init-hub              first run only: create hub.db and print the ayman token ONCE
#   scripts/prod.sh backup                run the backup now
#   scripts/prod.sh hub ARGS...           the hub admin CLI on the production db (agent list, token rotate ID, ...)
# --dry-run (install): render into $out and print what would happen; touches nothing else.
# Layout: docs/runbooks/production.md. Secrets are files (0600) or Keychain items, never plists.
set -euo pipefail
cd "$(dirname "$0")/.."
REPO="$(pwd -P)"
UID_="$(id -u)"
UNITS=(hub brain-mcp brain-indexer backup)
SERVICES=(hub brain-mcp brain-indexer)
DATA="${AGENT_INFRA_DATA:-$HOME/Library/Application Support/agent-infra}"
LOGS="${AGENT_INFRA_LOGS:-$HOME/Library/Logs/agent-infra}"
AGENTS="${AGENT_INFRA_AGENTS:-$HOME/Library/LaunchAgents}"
export AGENT_INFRA_DATA="$DATA" AGENT_INFRA_LOGS="$LOGS" AGENT_INFRA_AGENTS="$AGENTS"

die() { echo "prod.sh: $*" >&2; exit 1; }
command -v uv >/dev/null || die "uv not found: brew install uv"
UV="$(command -v uv)"
export AGENT_INFRA_UV="$UV"
ops() { uv run --frozen --no-dev python -m ops "$@"; }

valid_service() { local s; for s in "${SERVICES[@]}"; do [ "$s" = "$1" ] && return 0; done; return 1; }

mkdirs() {
  local d
  for d in "$DATA" "$DATA/hub" "$DATA/indexer" "$DATA/backups" "$DATA/backups/hub" "$DATA/secrets" "$LOGS"; do
    mkdir -p "$d"; chmod 700 "$d"
  done
  mkdir -p "$AGENTS"
}

cmd="${1:-}"; [ $# -gt 0 ] && shift
case "$cmd" in
  install)
    dry=0; [ "${1:-}" = "--dry-run" ] && dry=1
    if [ "$dry" = 1 ]; then
      out="${TMPDIR:-/tmp}/agent-infra-prod-dry-run"; mkdir -p "$out"
      echo ">> dry run: rendering plists into $out (nothing is installed, no directories created)"
      ops render --out "$out" --uv "$UV"
      for s in "${SERVICES[@]}"; do ops run "$s" --dry-run >/dev/null 2>&1 && echo "   $s: would start" || echo "   $s: would NOT start yet (see \`ops check $s\`)"; done
      exit 0
    fi
    mkdirs
    echo ">> uv sync --frozen --no-dev"; uv sync --frozen --no-dev >/dev/null
    ops render --out "$AGENTS" --uv "$UV" >/dev/null
    for u in "${UNITS[@]}"; do
      plist="$AGENTS/com.agent-infra.$u.plist"
      plutil -lint "$plist" >/dev/null
      launchctl bootout "gui/$UID_/com.agent-infra.$u" 2>/dev/null || true
      if [ "$u" != backup ] && ! ops check "$u"; then
        echo ">> $u: installed but NOT started (fix the problems above, then: scripts/prod.sh restart $u)"
        continue
      fi
      launchctl bootstrap "gui/$UID_" "$plist"
      echo ">> $u: loaded"
    done
    ;;
  uninstall)
    for u in "${UNITS[@]}"; do
      launchctl bootout "gui/$UID_/com.agent-infra.$u" 2>/dev/null || true
      rm -f "$AGENTS/com.agent-infra.$u.plist"
      echo ">> $u: removed"
    done
    echo ">> data ($DATA) and logs ($LOGS) kept"
    ;;
  status)
    for u in "${UNITS[@]}"; do
      if launchctl print "gui/$UID_/com.agent-infra.$u" >/tmp/.prod-status.$$ 2>&1; then
        st="$(grep -E '^\s*state =' /tmp/.prod-status.$$ | head -1 | sed 's/^[[:space:]]*//')"
        echo "launchd  $u: ${st:-loaded}"
      else
        echo "launchd  $u: not loaded"
      fi
    done
    rm -f /tmp/.prod-status.$$
    ops health || rc=$?
    ops ram || true
    exit "${rc:-0}"
    ;;
  restart)
    t="${1:-}"
    if [ -n "$t" ]; then
      valid_service "$t" || die "service must be one of: ${SERVICES[*]}"
      list=("$t")
    else
      list=("${SERVICES[@]}")
    fi
    for s in "${list[@]}"; do
      if ! ops check "$s"; then echo ">> $s: not restarted (problems above)"; continue; fi
      if launchctl print "gui/$UID_/com.agent-infra.$s" >/dev/null 2>&1; then
        launchctl kickstart -k "gui/$UID_/com.agent-infra.$s"
      else
        launchctl bootstrap "gui/$UID_" "$AGENTS/com.agent-infra.$s.plist"
      fi
      echo ">> $s: restarted"
    done
    ;;
  logs)
    t="${1:-}"
    if [ -n "$t" ]; then
      valid_service "$t" || [ "$t" = backup ] || die "unknown service"
      exec tail -n 100 -F "$LOGS/$t.log" "$LOGS/$t.err.log"
    fi
    exec tail -n 40 -F "$LOGS"/*.log
    ;;
  init-hub)
    mkdirs
    [ ! -f "$DATA/hub/hub.db" ] || die "hub.db already exists ($DATA/hub/hub.db): refusing to re-initialise"
    echo ">> initialising $DATA/hub/hub.db. The ayman admin token is printed ONCE below: store it (Keychain/1Password), it is not saved anywhere." >&2
    HUB_DB_PATH="$DATA/hub/hub.db" uv run --frozen --no-dev python -m hub init
    chmod 600 "$DATA/hub/hub.db"
    ;;
  backup)
    ops backup
    ;;
  hub)
    # the hub admin CLI against the PRODUCTION database, e.g.: scripts/prod.sh hub agent list
    [ -f "$DATA/hub/hub.db" ] || die "no production database yet: run init-hub first"
    HUB_DB_PATH="$DATA/hub/hub.db" exec uv run --frozen --no-dev python -m hub "$@"
    ;;
  *)
    sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//'
    exit 2
    ;;
esac
