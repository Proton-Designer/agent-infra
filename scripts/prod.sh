#!/usr/bin/env bash
# Production on the Mini, native (no Docker): launchd LaunchAgents for hub, brain-mcp, brain-indexer
# and the nightly backup. Neo4j runs as its own KeepAlive agent com.agent-infra.neo4j
# (integrations/launchd/install-neo4j-agent.sh; never `brew services restart`, TASK-052).
#   scripts/prod.sh install [--dry-run]   dirs 0700, render plists, load services whose secrets exist
#   scripts/prod.sh uninstall             unload and remove the plists (data and logs are kept)
#   scripts/prod.sh status                launchd state + every /healthz + Neo4j + RAM vs budget + Funnel exposure check
#   scripts/prod.sh restart [service]     restart one service (hub|brain-mcp|brain-indexer|neo4j) or all of hub/brain-mcp/brain-indexer
#   scripts/prod.sh logs [service]        tail the logs (default: all)
#   scripts/prod.sh init-hub              first run only: create hub.db and print the ayman token ONCE
#   scripts/prod.sh backup                run the backup now
#   scripts/prod.sh hub ARGS...           the hub admin CLI on the production db (agent list, token rotate ID, ...)
#   scripts/prod.sh brain ARGS...         the brain CLI with the production env (rebuild, suggest-links, status); rebuild needs the indexer stopped
#   scripts/prod.sh restore-check FILE    open a backup read-only: integrity_check + row counts (the restore drill)
# --dry-run (install): render into a fresh mktemp dir; no .venv change, no network, no launchctl, no dirs created.
# Layout: docs/runbooks/production.md. Secrets are files (0600) or Keychain items, never plists.
set -euo pipefail
cd "$(dirname "$0")/.."
REPO="$(pwd -P)"
UID_="$(id -u)"
# shellcheck source=../integrations/launchd/lib.sh
. "$REPO/integrations/launchd/lib.sh"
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
SYNC=("--frozen" "--no-dev")   # install/real runs may sync the env; --dry-run never does (set below)
ops() { uv run "${SYNC[@]}" python -m ops "$@"; }

valid_service() { local s; for s in "${SERVICES[@]}"; do [ "$s" = "$1" ] && return 0; done; return 1; }

# Create a directory 0700 only if WE create it; an existing one must already be ours and private
# (we never chmod something that was there before).
mkdir_private() {
  local d="$1"
  if [ -e "$d" ]; then
    [ -d "$d" ] && [ ! -L "$d" ] && [ -O "$d" ] || die "$d exists but is not a plain directory owned by you: refusing to use it"
    local mode; mode="$(stat -f '%Lp' "$d")"
    case "$mode" in 700|500|600) ;; *) die "$d exists with mode $mode; fix it yourself (chmod 700) or point AGENT_INFRA_DATA/AGENT_INFRA_LOGS elsewhere" ;; esac
  else
    mkdir -p "$d"; chmod 700 "$d"
  fi
}

mkdirs() {
  local d
  for d in "$DATA" "$LOGS"; do mkdir_private "$d"; done
  for d in hub indexer backups backups/hub secrets; do mkdir_private "$DATA/$d"; done
  mkdir -p "$AGENTS"
}

cmd="${1:-}"; [ $# -gt 0 ] && shift
case "$cmd" in
  install)
    dry=0; [ "${1:-}" = "--dry-run" ] && dry=1
    if [ "$dry" = 1 ]; then
      [ -x "$REPO/.venv/bin/python" ] || die 'no .venv yet: run uv sync --frozen --no-dev first (a dry run never installs anything)'
      SYNC=("--no-sync")   # no .venv change, no network
      out="$(mktemp -d "${TMPDIR:-/tmp}/agent-infra-dry-run.XXXXXX")"
      echo ">> dry run: rendering plists into $out (nothing is installed, no directories created, .venv untouched)"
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
      loaded=0; launchctl print "gui/$UID_/com.agent-infra.$u" >/dev/null 2>&1 && loaded=1
      # check FIRST: a failing check must never stop a service that is running today
      if [ "$u" != backup ] && ! ops check "$u"; then
        if [ "$loaded" = 1 ]; then echo ">> $u: new plist written but the running instance was LEFT RUNNING (fix the problems above, then: scripts/prod.sh restart $u)"
        else echo ">> $u: installed but NOT started (fix the problems above, then: scripts/prod.sh restart $u)"; fi
        continue
      fi
      if [ "$u" = backup ]; then scheduled=--scheduled; else scheduled=""; fi
      launchd_reload "com.agent-infra.$u" "$plist" $scheduled || { echo ">> $u: NOT loaded (see above); the other units continue"; rc=1; continue; }
      echo ">> $u: loaded"
    done
    exit "${rc:-0}"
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
      if info="$(launchctl print "gui/$UID_/com.agent-infra.$u" 2>&1)"; then
        st="$(printf '%s\n' "$info" | grep -E '^[[:space:]]*state =' | head -1 | sed 's/^[[:space:]]*//')"
        echo "launchd  $u: ${st:-loaded}"
      else
        echo "launchd  $u: not loaded"
      fi
    done
    if launchctl print "gui/$UID_/com.agent-infra.neo4j" >/dev/null 2>&1; then echo "launchd  neo4j: loaded (com.agent-infra.neo4j)"; else echo "launchd  neo4j: not under com.agent-infra.neo4j (run integrations/launchd/install-neo4j-agent.sh)"; fi
    ops health || rc=$?
    ops ram || true
    # public exposure (ADR 0010): fails the status if anything but 127.0.0.1:8720 is funnelled
    scripts/tailscale-expose.sh check || rc=$?
    exit "${rc:-0}"
    ;;
  restart)
    t="${1:-}"
    if [ "$t" = neo4j ]; then  # our KeepAlive Neo4j agent (TASK-052; never `brew services restart`)
      # TASK-089 (087 S2): the same ordering as the other services, no `kickstart -k`: bootout, wait until the job AND its
      # loopback ports (bolt 7687, http 7474, https 7473) are gone, bootstrap, wait for the http endpoint (Neo4j needs 20-40 s).
      launchctl print "gui/$UID_/com.agent-infra.neo4j" >/dev/null 2>&1 || die "Neo4j is not under com.agent-infra.neo4j: run integrations/launchd/install-neo4j-agent.sh"
      plist="$AGENTS/com.agent-infra.neo4j.plist"
      [ -f "$plist" ] || die "neo4j: NOT restarted: $plist is missing (integrations/launchd/install-neo4j-agent.sh)"
      # the JVM must be GONE too (it closes bolt before it releases the store lock: a start in between dies on the lock, TASK-099)
      LAUNCHD_GONE_PATTERN='org\.neo4j\.server' LAUNCHD_FREE_PORTS="7687 7474 7473" launchd_reload com.agent-infra.neo4j "$plist" || { echo ">> neo4j: NOT restarted: it was booted out and is NOT running (see above)"; exit 1; }
      LAUNCHD_HEALTHY_S="${LAUNCHD_HEALTHY_S:-90}" launchd_wait_healthy com.agent-infra.neo4j http://127.0.0.1:7474/ || { echo ">> neo4j: restarted but NOT healthy (see above)"; exit 1; }
      launchd_wait_listening com.agent-infra.neo4j 7687 "${LAUNCHD_HEALTHY_S:-90}" || { echo ">> neo4j: restarted but bolt 7687 is NOT answering (see above)"; exit 1; }
      echo ">> neo4j: restarted, http://127.0.0.1:7474/ and bolt 7687 answer"
      exit 0
    fi
    if [ -n "$t" ]; then
      valid_service "$t" || die "service must be one of: ${SERVICES[*]}"
      list=("$t")
    else
      list=("${SERVICES[@]}")
    fi
    # TASK-087: never `launchctl kickstart -k` (it starts the new process while the old one still holds its ports: Errno 48,
    # a crash loop of ~1 min on 2026-11-22). bootout, wait until the job AND its ports are gone, bootstrap, wait for /healthz.
    for s in "${list[@]}"; do
      if ! ops check "$s"; then echo ">> $s: NOT restarted (problems above)"; rc=1; continue; fi
      plist="$AGENTS/com.agent-infra.$s.plist"
      [ -f "$plist" ] || { echo ">> $s: NOT restarted: $plist is missing (scripts/prod.sh install)"; rc=1; continue; }
      ports="$(ops ports "$s")" || { echo ">> $s: NOT restarted: cannot work out its ports"; rc=1; continue; }
      url="$(ops url "$s")"
      # the hub used to drain open SSE/MCP streams for ~35 s (2026-11-23 00:20, 00:55); since hub.serve it cuts them after 2 s (measured restart: 6.3 s)
      LAUNCHD_FREE_PORTS="$ports" LAUNCHD_FREE_PORTS_S="${LAUNCHD_FREE_PORTS_S:-90}" launchd_reload "com.agent-infra.$s" "$plist" || { echo ">> $s: NOT restarted: it was booted out and is NOT running (see above)"; rc=1; continue; }
      launchd_wait_healthy "com.agent-infra.$s" "$url" || { echo ">> $s: restarted but NOT healthy (see above)"; rc=1; continue; }
      echo ">> $s: restarted, $url answers"
    done
    exit "${rc:-0}"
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
  restore-check)
    [ -n "${1:-}" ] || die "usage: prod.sh restore-check <backup file>"
    ops restore-check "$1"
    ;;
  brain)
    # the brain CLI with the production environment, e.g.: scripts/prod.sh brain rebuild
    ops brain "$@"
    ;;
  hub)
    # the hub admin CLI against the PRODUCTION database, e.g.: scripts/prod.sh hub agent list
    [ -f "$DATA/hub/hub.db" ] || die "no production database yet: run init-hub first"
    # through `ops hub`: the hub's own settings (prod.env: HUB_BRAIN_DEEN_AGENTS, HUB_OPEN_CONTACT_KINDS, ...) apply to the CLI too
    ops hub "$@"
    ;;
  *)
    sed -n "2,15p" "$0" | sed 's/^# \{0,1\}//'
    exit 2
    ;;
esac
