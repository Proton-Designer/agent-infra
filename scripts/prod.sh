#!/usr/bin/env bash
# Production on the Mini, native (no Docker): launchd LaunchAgents for hub, brain-mcp, brain-indexer
# and the nightly backup. Neo4j runs as its own KeepAlive agent com.agent-infra.neo4j
# (integrations/launchd/install-neo4j-agent.sh; never `brew services restart`, TASK-052).
#   scripts/prod.sh install [--dry-run]   dirs 0700, render plists, load services whose secrets exist
#   scripts/prod.sh uninstall             unload and remove the plists (data and logs are kept)
#   scripts/prod.sh deploy [SHA] [--dry-run] [--allow-unmerged]   TASK-176: prod runs from its OWN checkout ($DATA/deploy), never the dev tree. Checks out SHA
#                                         (default: main) there, uv sync --frozen --no-dev, backup, re-renders the plists, restarts hub, brain-mcp, brain-indexer one at
#                                         a time with a health check each (rolls back to the previous sha if one fails), then repoints team-supervisor/librarian/hub-node/selftest
#                                         and restarts every other KeepAlive job that runs from the deploy dir (scripts/stale-code.sh list)
#   scripts/prod.sh status                the deployed sha + launchd state + every /healthz + Neo4j + RAM vs budget + Funnel exposure check
#   scripts/prod.sh restart [service]     restart one service (hub|brain-mcp|brain-indexer|neo4j) or all of hub/brain-mcp/brain-indexer
#   scripts/prod.sh stop <service> --why "..."   switch hub|brain-mcp|brain-indexer off on purpose: a note in $DATA/run/off says so
#                                         until `start` or the next deploy (OFF-NOTES: whatever loads missing jobs again leaves this one alone)
#   scripts/prod.sh start <service>       load it again and take the note away
#   scripts/prod.sh logs [service]        tail the logs (default: all)
#   scripts/prod.sh init-hub              first run only: create hub.db and print the ayman token ONCE
#   scripts/prod.sh backup                run the backup now
#   scripts/prod.sh set KEY VALUE         one setting into prod.env, written only if the file still loads afterwards
#   scripts/prod.sh hub ARGS...           the hub admin CLI on the production db (agent list, token rotate ID, ...)
#   scripts/prod.sh brain ARGS...         the brain CLI with the production env (rebuild, suggest-links, status); rebuild needs the indexer stopped; rebuild --diff does not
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
DEPLOY="${AGENT_INFRA_DEPLOY:-$DATA/deploy}"   # TASK-176: the checkout production runs from; only `deploy` changes it
export AGENT_INFRA_DATA="$DATA" AGENT_INFRA_LOGS="$LOGS" AGENT_INFRA_AGENTS="$AGENTS"

die() { echo "prod.sh: $*" >&2; exit 1; }
command -v uv >/dev/null || die "uv not found: brew install uv"
UV="$(command -v uv)"
export AGENT_INFRA_UV="$UV"
SYNC=("--frozen" "--no-dev")   # install/real runs may sync the env; --dry-run never does (set below)
ops() { uv run "${SYNC[@]}" python -m ops "$@"; }

# DEPLOY-LOCK: a deploy restarts the services itself and watches the hub's process afterwards: a restart by somebody else in
# between would roll a good release back. Its own children (AGENT_INFRA_HELD) pass.
not_while_deploying() {
  [ -z "${AGENT_INFRA_HELD:-}" ] || return 0
  ! python3 -I -S "$REPO/ops/hold.py" deploying "$DATA" >/dev/null 2>&1 \
    || die "NOT done: a deploy is at work and restarts the services itself. Try again when it is done ($LOGS/deploy.log)"
}

valid_service() { local s; for s in "${SERVICES[@]}"; do [ "$s" = "$1" ] && return 0; done; return 1; }

# Create a directory 0700 only if WE create it; an existing one must already be ours and private
# (we never chmod something that was there before).
mkdir_private() {
  local d="$1"
  if [ -e "$d" ]; then
    [ -d "$d" ] && [ ! -L "$d" ] && [ -O "$d" ] || die "$d exists but is not a plain directory owned by you: refusing to use it"
    local mode; mode="$(file_mode "$d")"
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
    if [ -e "$DEPLOY/.git" ] && [ "$REPO" != "$(cd "$DEPLOY" && pwd -P)" ]; then
      die "production runs from $DEPLOY (TASK-176): installing from this checkout would point the services back at the dev tree. Use: scripts/prod.sh deploy [sha]"
    fi
    mkdirs
    echo ">> uv sync --frozen --no-dev"; uv sync --frozen --no-dev >/dev/null
    ops render --out "$AGENTS" --uv "$UV" >/dev/null
    for u in "${UNITS[@]}"; do
      plist="$AGENTS/com.agent-infra.$u.plist"
      plist_lint "$plist" >/dev/null
      loaded=0; launchctl print "gui/$UID_/com.agent-infra.$u" >/dev/null 2>&1 && loaded=1
      # check FIRST: a failing check must never stop a service that is running today
      if [ "$u" != backup ] && ! ops check "$u"; then
        if [ "$loaded" = 1 ]; then echo ">> $u: new plist written but the running instance was LEFT RUNNING (fix the problems above, then: scripts/prod.sh restart $u)"
        else echo ">> $u: installed but NOT started (fix the problems above, then: scripts/prod.sh restart $u)"; fi
        continue
      fi
      if [ "$u" = backup ]; then scheduled=--scheduled; else scheduled=""; fi
      LAUNCHD_REAP=1 launchd_reload "com.agent-infra.$u" "$plist" $scheduled || { echo ">> $u: NOT loaded (see above); the other units continue"; rc=1; continue; }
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
    if [ -e "$DEPLOY/.git" ]; then
      dsha="$(git -C "$DEPLOY" rev-parse --short HEAD 2>/dev/null || echo '?')"
      msha="$(git -C "$REPO" rev-parse --short main 2>/dev/null || echo '?')"
      ahead="$(git -C "$REPO" rev-list --count "$dsha..main" 2>/dev/null || echo '?')"
      echo "deployed $dsha ($DEPLOY); main is $msha, $ahead commit(s) ahead"
    else
      echo "deployed: not yet (services run from $REPO); scripts/prod.sh deploy [sha] moves them to $DEPLOY"
    fi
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
    AGENT_INFRA_DEPLOY="$DEPLOY" scripts/stale-code.sh || rc=$?
    ops ram || true
    # public exposure (ADR 0010): fails the status if anything but 127.0.0.1:8720 is funnelled
    scripts/tailscale-expose.sh check || rc=$?
    exit "${rc:-0}"
    ;;
  stop | start)
    not_while_deploying
    # OFF-NOTES: a job switched off here is left off until `start` or the next deploy; one booted out by hand is taken for forgotten
    s="${1:-}"; why=""
    [ "${2:-}" != --why ] || why="${3:-}"
    case "$s" in "" | *[!a-z0-9-]*) die "usage: prod.sh $cmd <service>$([ "$cmd" = stop ] && echo ' --why "..."')" ;; esac
    plist="$AGENTS/com.agent-infra.$s.plist"
    [ -f "$plist" ] || die "$s: no such job ($plist is missing)"
    if [ "$cmd" = stop ]; then
      [ -n "$why" ] || die "stop needs --why: it is what the next person reads"
      python3 -I -S ops/offnote.py write "com.agent-infra.$s" --until open --why "$why" || die "$s: the off-note could not be written: not stopped"
      if ! "${LAUNCHCTL:-launchctl}" bootout "gui/$UID_/com.agent-infra.$s"; then
        # still loaded = it was not stopped: a note left behind would keep it off for good once it does go
        ! "${LAUNCHCTL:-launchctl}" print "gui/$UID_/com.agent-infra.$s" >/dev/null 2>&1 || python3 -I -S ops/offnote.py clear "com.agent-infra.$s"
        die "$s: launchctl bootout failed (was it loaded?)"
      fi
      echo ">> $s: stopped, and stays so until scripts/prod.sh start $s or the next deploy"
    else
      scheduled=""; grep -q '<key>KeepAlive</key>' "$plist" || scheduled=--scheduled
      LAUNCHD_WHY="start" LAUNCHD_REAP=1 launchd_reload "com.agent-infra.$s" "$plist" $scheduled || die "$s: NOT started (see above)"
      echo ">> $s: started"
    fi
    ;;
  restart)
    not_while_deploying
    t="${1:-}"
    mkdir -p "$DATA" && echo "$$" >"${DATA:?}/restart.lock"  # the keeper: silence is expected while this process lives
    trap 'rm -f -- "${DATA:?}/restart.lock"' EXIT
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
      LAUNCHD_REAP=1 LAUNCHD_FREE_PORTS="$ports" LAUNCHD_FREE_PORTS_S="${LAUNCHD_FREE_PORTS_S:-90}" launchd_reload "com.agent-infra.$s" "$plist" || { echo ">> $s: NOT restarted: it was booted out and is NOT running (see above)"; rc=1; continue; }
      if ! launchd_wait_healthy "com.agent-infra.$s" "$url"; then
        echo ">> $s: restarted but NOT healthy (see above)"; rc=1
        [ -z "${AGENT_INFRA_UNHEALTHY:-}" ] || echo "$s" >"$AGENT_INFRA_UNHEALTHY"  # deploy: it started; only its answer is bad
        continue
      fi
      echo ">> $s: restarted, $url answers"
    done
    exit "${rc:-0}"
    ;;
  deploy)
    # DEPLOY-LOCK: one deploy at a time. This script runs again as the child of ops/hold.py, which holds the lock
    if [ "${AGENT_INFRA_HELD:-}" != "$PPID" ] && [[ " $* " != *" --dry-run "* ]]; then
      mkdir_private "$DATA"
      exec python3 -I -S "$REPO/ops/hold.py" run "$DATA" -- "$REPO/scripts/prod.sh" deploy "$@"
    fi
    # TASK-176 (incident 2026-11-24 13:3x: prod read templates from the dev tree that a merge had just changed, every chat page 500'd).
    # Production runs from $DEPLOY, a detached git worktree changed ONLY here. Services are switched one at a time, each health-checked.
    dry=0; sha=""; unmerged=0
    for a in "$@"; do
      case "$a" in --dry-run) dry=1 ;; --allow-unmerged) unmerged=1 ;; -*) die "unknown flag $a" ;; *) sha="$a" ;; esac
    done
    git -C "$REPO" rev-parse --git-dir >/dev/null 2>&1 || die "$REPO is not a git checkout"
    if [ -e "$DEPLOY/.git" ] && [ "$REPO" = "$(cd "$DEPLOY" && pwd -P)" ]; then die "run deploy from the dev checkout, not from $DEPLOY"; fi
    want="$(git -C "$REPO" rev-parse --verify "${sha:-main}^{commit}" 2>/dev/null)" || die "unknown revision ${sha:-main}"
    if [ "$unmerged" = 0 ] && ! git -C "$REPO" merge-base --is-ancestor "$want" main 2>/dev/null; then
      die "${want:0:7} is not on main: production only runs merged code (--allow-unmerged to override)"
    fi
    # the dev tree prod ran from before: the MAIN checkout of this repo (this script may run from another worktree)
    MAIN="$(git -C "$REPO" worktree list --porcelain | sed -n '1s/^worktree //p')"; MAIN="${MAIN:-$REPO}"
    # a path match must end at a boundary (/ < " ') so /x/agent-infra-wt/eng3 is never rewritten as if it were /x/agent-infra
    MAIN_RE="$(printf '%s' "$MAIN" | sed 's/[][\.*^$|(){}+?\/]/\\&/g')"; MAIN_RE="($MAIN_RE)([/<\"'\''])"
    DEPLOY_REP="$(printf '%s' "$DEPLOY" | sed 's/[\&|]/\\&/g')"
    mentions_main() { grep -Eq -e "$MAIN_RE" "$1"; }
    repoint_main() { sed -E "s|$MAIN_RE|$DEPLOY_REP\\2|g" "$1"; }
    prev=""; [ -e "$DEPLOY/.git" ] && prev="$(git -C "$DEPLOY" rev-parse HEAD)"
    # PIPELINE-TRUTH F: the deployed code is asked about the range; only its explicit refusal (3) stops, anything else goes on
    if [ "$dry" = 0 ] && [ -n "$prev" ] && [ "$prev" != "$want" ] && [ -x "$DEPLOY/scripts/prod.sh" ] && [ -f "$DATA/hub/hub.db" ] \
      && git -C "$REPO" merge-base --is-ancestor "$prev" "$want" 2>/dev/null; then
      gate_rc=0; "$DEPLOY/scripts/prod.sh" hub pipeline-check-deploy --repo "$MAIN" --range "$prev..$want" || gate_rc=$?
      [ "$gate_rc" != 3 ] || die "deploy refused: commits no card names (add a card, or the gate's mode is in console > Rules > Gates)"
    fi
    [ "$prev" != "$want" ] || echo ">> ${want:0:7} is already deployed; re-running the switch (renders plists, restarts, health-checks)"
    EXTRAS=(team-supervisor librarian hub-node selftest weekly-drills weekly-probe)
    if [ "$dry" = 1 ]; then
      echo ">> dry run: nothing is changed"
      echo "   deploy dir      : $DEPLOY $([ -n "$prev" ] && echo "(now ${prev:0:7})" || echo '(does not exist yet: git worktree add)')"
      echo "   target sha      : ${want:0:7}  $(git -C "$REPO" log -1 --format=%s "$want" | cut -c1-80)"
      if [ -n "$prev" ]; then
        echo "   files changed   : $(git -C "$REPO" diff --name-only "$prev" "$want" | wc -l | tr -d ' ')"
        mig="$(git -C "$REPO" diff --name-only "$prev" "$want" -- hub/db/migrations | tr '\n' ' ')"
        echo "   new migrations  : ${mig:-none} (applied by the hub at its start, after a backup)"
        [ -z "$mig" ] || ops migrations --repo "$REPO" "$prev" "$want" 2>/dev/null | sed 's/^/                     /' || true
      else
        echo "   migrations      : whatever the hub has not applied yet (backup first)"
      fi
      echo "   steps           : uv sync --frozen --no-dev in the deploy dir; backup; re-render plists; restart ${SERVICES[*]} one by one with health checks; roll back to ${prev:+${prev:0:7}}${prev:-the dev tree $MAIN} on a failed check"
      for u in "${UNITS[@]}"; do
        pl="$AGENTS/com.agent-infra.$u.plist"
        [ -f "$pl" ] && echo "   plist (render)  : $pl: repo path $(grep -o '/[^<]*agent-infra[^<]*' "$pl" | grep -v -E 'Logs|Application Support|/\.' | sort -u | head -1 || true) -> $DEPLOY" || echo "   plist (render)  : $pl (missing; rendered, not loaded)"
      done
      for u in team-supervisor hub-node; do
        pl="$AGENTS/com.agent-infra.$u.plist"
        [ -f "$pl" ] && grep -q '<string>[^<]*/uv</string>' "$pl" && echo "   plist (no uv)   : $pl: rewritten to start from $DEPLOY/.venv/bin/python, then reloaded"
      done
      for u in "${EXTRAS[@]}"; do
        pl="$AGENTS/com.agent-infra.$u.plist"
        if [ -f "$pl" ] && mentions_main "$pl"; then echo "   plist (repoint) : $pl: $MAIN -> $DEPLOY, then reload"; else echo "   plist (repoint) : $u: nothing to do ($( [ -f "$pl" ] && echo 'does not mention this checkout' || echo 'not installed'))"; fi
      done
      lib="${LIBRARIAN_DIR:-$HOME/.agent-infra/librarian}/.mcp.json"
      [ -f "$lib" ] && mentions_main "$lib" && echo "   config          : $lib (brain_write): $MAIN -> $DEPLOY (a running librarian session reads it at its next start)"
      echo "   restarted too   : $(AGENT_INFRA_DEPLOY="$DEPLOY" "$REPO/scripts/stale-code.sh" list | grep -v -x -e hub -e brain-mcp -e brain-indexer | tr '\n' ' ')(long-running jobs that run from the deploy dir)"
      echo "   skill scripts   : $HOME/.claude/skills/overnight-session/scripts (the pane scripts, where that skill is installed; old copies kept as .bak)"
      echo "   NOT touched     : ~/.zshenv HUB_REPO (dev shells and hub_channel in dev sessions), Neo4j, the data dir"
      exit 0
    fi
    mkdirs
    dlog="$LOGS/deploy.log"
    say() { echo ">> $*"; printf '%s %s\n' "$(date -u +%FT%TZ)" "$*" >>"$dlog"; }
    # the folder that older code knows (its deploys take it, its readers look for it); `ours` in it: the flock decides
    old="$DATA/deploy.lock"
    # when a process started; "" = none, or only its entry is left (state Z: it ended and nobody has collected it yet)
    born() { /bin/ps -o stat= -o lstart= -p "$1" 2>/dev/null | awk '$1 !~ /^Z/ { $1 = ""; sub(/^ +/, ""); print }'; }
    if [ -e "$old" ]; then
      if [ -e "$old/ours" ]; then
        was_pid=""; was_born=""; read -r was_pid was_born <"$old/ours" || true
        [ -z "$was_pid" ] || [ -z "$was_born" ] || [ "$(born "$was_pid" || true)" != "$was_born" ] \
          || die "another deploy is still running (process $was_pid), though what held its lock is gone: wait for it"
        say "the last deploy was killed and left $old: taken away"
      elif [ -n "$(find "$old" -maxdepth 0 -mmin +60 2>/dev/null)" ]; then say "$old is over 60 min old and nobody says whose it is: taken away"
      else die "another deploy is running ($old); remove it if it is stale"; fi
      rm -f "${old:?}/ours"; rmdir "${old:?}"
    fi
    # not `mkdir && printf`: `set -e` does not stop at a failing left side, and an older deploy may have taken the folder just now
    mkdir "$old" 2>/dev/null || die "another deploy is running ($old)"
    printf '%s %s\n' "$$" "$(born "$$")" >"$old/ours"
    trap 'rm -f "${DATA:?}/deploy.lock/ours"; rmdir "${DATA:?}/deploy.lock" 2>/dev/null || true' EXIT
    in_deploy() { ( cd "$DEPLOY" && "$@" ); }
    render_from() {  # $1 = a checkout: write the prod plists pointing at it
      ( cd "$1" && uv run --frozen --no-dev python -m ops render --out "$AGENTS" --uv "$UV" >/dev/null )
    }
    switch_to() {  # $1 = sha: the deploy dir at that sha with its env synced
      if [ -e "$DEPLOY/.git" ]; then
        [ -z "$(git -C "$DEPLOY" status --porcelain)" ] || die "$DEPLOY has local changes: nothing there is ever edited by hand; clean it first"
        git -C "$DEPLOY" checkout -q --detach "$1"
      else
        git -C "$REPO" worktree add -q --detach "$DEPLOY" "$1"
      fi
      in_deploy uv sync --frozen --no-dev >/dev/null
    }
    mark() {  # run/deploy.json: how far this deploy got (written whole, swapped in). $1 = step, $2 = service
      printf '{"from":"%s","to":"%s","step":"%s","service":"%s","at":"%s"}\n' "$prev" "$want" "$1" "${2:-}" "$(date -u +%FT%TZ)" \
        >"$DATA/run/deploy.json.new" && mv -f "$DATA/run/deploy.json.new" "$DATA/run/deploy.json"
    }
    waits=""  # who the Brain's indexer waits for, when it was let through
    indexer_waits_outside() {  # brain-indexer started but is red: proven to be somebody else's fault (Google, Neo4j, the network)?
      local url end got
      url="$(ops url brain-indexer)" || return 1
      end=$((SECONDS + ${DEPLOY_INDEXER_WAIT_S:-90}))
      while :; do
        got="$("${CURL:-curl}" -sS --max-time 2 "$url" 2>/dev/null | python3 -I -S "$REPO/ops/deploy_check.py" indexer)" || got=unknown
        case "$got" in
          ok) return 0 ;;
          outside:*) waits="${got#outside:}"; say "brain-indexer: red, but it waits for $waits: no reason to roll back"; return 0 ;;
          ours) return 1 ;;
        esac
        [ "$SECONDS" -lt "$end" ] || return 1
        sleep "${LAUNCHD_POLL_S:-1}"
      done
    }
    restart_all() {  # $1 = checkout whose prod.sh does the restarts; returns the first failing service on stdout's last line
      local s code bad="$DATA/run/deploy.unhealthy"
      for s in "${SERVICES[@]}"; do
        if python3 -I -S "$REPO/ops/offnote.py" counts "com.agent-infra.$s"; then say "$s: was stopped on purpose (prod.sh stop): this deploy starts it again"; fi
        mark restarting "$s"; rm -f "$bad"; code=0
        AGENT_INFRA_UNHEALTHY="$bad" "$1/scripts/prod.sh" restart "$s" || code=$?
        [ "$code" != 0 ] || continue
        if [ "$s" = brain-indexer ] && [ -f "$bad" ] && indexer_waits_outside; then continue; fi
        echo "$s" >"$DATA/deploy.failed"; return 1
      done
    }
    # DEPLOY-RESTARTS-ALL: every long-running job that runs code from the deploy dir is restarted (hub, brain-* above, one by one;
    # the rest here). Healthy = it has a pid and keeps the same one for LAUNCHD_SETTLE_S (a crash loop changes or loses it).
    pid_of() { "${LAUNCHCTL:-launchctl}" print "gui/$UID_/com.agent-infra.$1" 2>/dev/null | sed -n 's/^[[:space:]]*pid = \([0-9][0-9]*\).*/\1/p' | head -1 || true; }
    restart_long() {
      local u pl pid fail=0
      for u in $(AGENT_INFRA_DEPLOY="$DEPLOY" "$REPO/scripts/stale-code.sh" list); do
        valid_service "$u" && continue
        pl="$AGENTS/com.agent-infra.$u.plist"
        "${LAUNCHCTL:-launchctl}" print "gui/$UID_/com.agent-infra.$u" >/dev/null 2>&1 || { say "$u: not loaded: left alone"; continue; }
        if ! launchd_reload "com.agent-infra.$u" "$pl"; then say "$u: NOT restarted (see above)"; fail=1; continue; fi
        pid="$(pid_of "$u")"; sleep "${LAUNCHD_SETTLE_S:-5}"
        if [ -n "$pid" ] && [ "$(pid_of "$u")" = "$pid" ]; then say "$u: restarted (pid $pid)"
        else say "$u: restarted but NOT healthy (no steady process): see $LOGS/$u.err.log"; fail=1; fi
      done
      return "$fail"
    }
    hub_numbers() {  # the job's and the hub's own process number (the hub writes it at each start): either changing = it died
      printf '%s/%s' "$(pid_of hub)" "$(sed -n 's/.*"pid": *\([0-9]*\).*/\1/p' "$DATA/hub/hub.db.owner" 2>/dev/null | head -1)"
    }
    hub_ended() {  # the loops a /readyz body on stdin says have ended, one a line
      python3 -I -S "$REPO/ops/deploy_check.py" ended
    }
    readyz() {  # the hub's /readyz body; "" when it does not answer
      local url
      url="$(ops url hub)" || return 0
      "${CURL:-curl}" -sS --max-time 5 "${url%/healthz}/readyz" 2>/dev/null || true
    }
    soak() {  # the new hub stays up, with every loop, for a while. Disk and other machines' loops do not count
      local secs="${DEPLOY_SOAK_S:-120}" end first now body new silent=0
      [ "$secs" -gt 0 ] || return 0
      first="$(hub_numbers)"
      mark soak hub
      say "soak: watching the hub for ${secs}s"
      end=$((SECONDS + secs))
      while [ "$SECONDS" -lt "$end" ]; do
        sleep "${DEPLOY_SOAK_EVERY_S:-5}"
        now="$(hub_numbers)"
        [ "$now" = "$first" ] || { say "soak: the hub did not stay up (process $first, now $now)"; return 1; }
        body="$(readyz)"
        # one that had ended before the switch (a bridge with a bad sign-in) is not this release's doing: it must not hold releases back
        new="$(printf '%s' "$body" | hub_ended | grep -Fxv -e "$ended_before" | tr '\n' ',')" || true
        [ -z "$new" ] || { say "soak: a background loop of the hub has ended since the switch: ${new%,}"; return 1; }
        if [ -n "$body" ]; then silent=0
        else silent=$((silent + 1)); [ "$silent" -lt 3 ] || { say "soak: the hub has stopped answering"; return 1; }
        fi
      done
    }
    reload_backup() {  # a scheduled job keeps the arguments it was loaded with: its new plist counts only after a reload
      local l=com.agent-infra.backup now
      now="$("${LAUNCHCTL:-launchctl}" print "gui/$UID_/$l" 2>/dev/null)" || return 0  # not loaded: left alone
      if printf '%s\n' "$now" | grep -q '^[[:space:]]*pid = '; then say "backup: it is running now, so it keeps its old plist until the next deploy"; return 0; fi
      launchd_reload "$l" "$AGENTS/$l.plist" --scheduled || { say "backup: the nightly job is NOT reloaded (see above)"; return 1; }
    }
    last_resort() {  # after a failed rollback nothing stays switched off: load what is not loaded, once, with what is there
      local s url bad=""
      for s in "${SERVICES[@]}"; do
        "${LAUNCHCTL:-launchctl}" print "gui/$UID_/com.agent-infra.$s" >/dev/null 2>&1 \
          || LAUNCHD_REAP=1 launchd_reload "com.agent-infra.$s" "$AGENTS/com.agent-infra.$s.plist" || true
        url="$(ops url "$s")" && launchd_wait_healthy "com.agent-infra.$s" "$url" || bad="$bad $s"
      done
      local how="not healthy:$bad"
      [ -n "$bad" ] || how="every service answers after one more try, but look at why"
      say "ROLLBACK FAILED too: $how. Check scripts/prod.sh status and the logs; the pre-deploy backup is in $DATA/backups/hub"
    }
    drop_deploy_dir() {  # no deploy existed before this one: a failed first deploy must not leave the bad sha behind as "deployed"
      git -C "$REPO" worktree remove --force "$DEPLOY" >/dev/null 2>&1 || true
    }
    rollback() {
      say "ROLLBACK: $(cat "$DATA/deploy.failed" 2>/dev/null || echo '?') failed its check on ${want:0:7}"
      if [ -n "$prev" ]; then
        local breaks; breaks="$(ops migrations --breaking --repo "$REPO" "$prev" "$want" 2>/dev/null)" || breaks=""
        if ( switch_to "$prev" ) && render_from "$DEPLOY" && restart_all "$DEPLOY"; then  # a subshell: its `die` ends it, not us
          mark rolled_back
          restart_long || true
          reload_backup || true
          say "rolled back to ${prev:0:7}; all services healthy (migrations are forward-only: the pre-deploy backup is in $DATA/backups/hub)"
          [ -z "$breaks" ] || say "LOOK: the database keeps the new schema, and $(echo "$breaks" | tr '\n' ';') errors that were not there before come from that. Going back to the backup loses what was written since (docs/runbooks/production.md, Restore)"
          # PIPELINE-DERIVE: cards completed on what was just taken back go to review again (older code has no such command)
          "$DEPLOY/scripts/prod.sh" hub pipeline-derive 2>&1 | tee -a "$dlog" || true
        else
          last_resort; mark failed
        fi
      else
        if render_from "$MAIN" && restart_all "$MAIN"; then
          mark rolled_back; drop_deploy_dir; say "rolled back to the dev tree $MAIN; all services healthy (deploy dir removed: nothing is deployed yet)"
        else last_resort; mark failed
        fi
      fi
    }
    say "deploy ${prev:+${prev:0:7} -> }${want:0:7} (deploy dir $DEPLOY)"
    ended_before=""  # what had ended on the hub that runs now, asked before anything is switched
    [ -z "$prev" ] || ended_before="$(readyz | hub_ended)" || true
    switch_to "$want" || die "could not switch the deploy dir to ${want:0:7}"
    mark switched
    mkdir -p "$DATA/deploy-plists.prev"; cp -p "$AGENTS"/com.agent-infra.*.plist "$DATA/deploy-plists.prev/" 2>/dev/null || true
    say "backup (before anything restarts or migrates)"
    mark backup
    if ! in_deploy scripts/prod.sh backup; then
      if [ -n "$prev" ]; then switch_to "$prev" >/dev/null 2>&1 || true; else drop_deploy_dir; fi
      mark failed
      die "backup failed: nothing was restarted"
    fi
    render_from "$DEPLOY"
    rm -f "$DATA/deploy.failed"
    if ! restart_all "$DEPLOY"; then rollback; exit 1; fi
    if [ -z "$waits" ]; then say "hub, brain-mcp and brain-indexer healthy on ${want:0:7}"
    else say "hub and brain-mcp healthy on ${want:0:7}; brain-indexer is up and waits for $waits"; fi
    mark rest
    for u in "${EXTRAS[@]}"; do
      pl="$AGENTS/com.agent-infra.$u.plist"
      if [ -f "$pl" ] && mentions_main "$pl"; then
        repoint_main "$pl" >"$pl.new" && plist_lint "$pl.new" >/dev/null && mv -f "$pl.new" "$pl" || { rm -f "$pl.new"; say "$u: plist NOT repointed (still the dev tree)"; rc=1; continue; }
        # a long-running one is (re)started below, once; a scheduled one is reloaded here so launchd reads its new plist
        if "$REPO/scripts/stale-code.sh" list | grep -qx "$u"; then say "$u: repointed to $DEPLOY"
        elif launchd_reload "com.agent-infra.$u" "$pl"; then say "$u: repointed to $DEPLOY and reloaded"; else say "$u: repointed but NOT reloaded (see above)"; rc=1; fi
      fi
    done
    # START-CHAIN I9: the two long-running services that still start through uv start from the release's own Python from here on.
    # restart_long, next, loads the new plist. Never fails a deploy: a plist that cannot be rewritten stays as it was
    for u in team-supervisor hub-node; do
      pl="$AGENTS/com.agent-infra.$u.plist"
      [ -f "$pl" ] && grep -qF "$DEPLOY" "$pl" || continue
      ops no-uv "$pl" 2>&1 | tee -a "$dlog" || true
    done
    lib="${LIBRARIAN_DIR:-$HOME/.agent-infra/librarian}/.mcp.json"
    if [ -f "$lib" ] && mentions_main "$lib"; then
      repoint_main "$lib" >"$lib.new" && mv -f "$lib.new" "$lib" && say "librarian brain_write config repointed ($lib)"
    fi
    # the librarian's instructions live outside the checkout: a release brings them along, and its next check starts a fresh
    # conversation that reads them. Only where it is installed; its permissions (settings.json) change only by the installer
    libdir="${LIBRARIAN_DIR:-$HOME/.agent-infra/librarian}"
    if [ -f "$libdir/CLAUDE.md" ]; then
      for pair in "integrations/librarian/CLAUDE.md CLAUDE.md" "docs/brain-structure.md BRAIN-STRUCTURE.md"; do
        src="$DEPLOY/${pair% *}" dst="$libdir/${pair#* }"
        if [ -f "$src" ] && ! cmp -s "$src" "$dst" && install -m 644 "$src" "$dst"; then
          echo 0 >"$libdir/.conversation-started" && say "librarian: new ${pair#* } installed; a fresh conversation follows"
        fi
      done
    fi
    restart_long || rc=1
    reload_backup || rc=1
    if ! soak; then echo hub >"$DATA/deploy.failed"; rollback; exit 1; fi
    # the keeper's own new version, only where one runs already (or the watchdog it takes the place of). Never fails a deploy that is
    # live: a version that cannot work is not taken, and the one before goes on
    if [ -f "$AGENTS/com.agent-infra.keeper.plist" ] || [ -f "$AGENTS/com.agent-infra.watchdog.plist" ]; then
      if AGENTS_DIR="$AGENTS" "$DEPLOY/integrations/launchd/install-keeper.sh" --load >>"$dlog" 2>&1; then say "keeper: the new version runs"
      elif [ -d "$DATA/run/keeper.good" ]; then say "keeper: the new version was NOT taken, the one before goes on (see $dlog)"; rc=1
      else say "keeper: it could not be put in, and the watchdog is gone: NOTHING repairs a frozen service now (see $dlog)"; rc=1; fi
    fi
    mark done
    say "deployed ${want:0:7}${waits:+, the Brain indexer waits for $waits}"
    # TYPE-ONCE ship step: agents run the overnight-session skill's copies of the pane scripts, so they ship with the code.
    # Only where that skill is installed; never fails a deploy that is already live.
    skill="$HOME/.claude/skills/overnight-session/scripts"
    if [ -d "$skill" ] && [ -f "$DEPLOY/scripts/overnight/install-skill-scripts.sh" ]; then
      TYPEONCE="$DEPLOY/hub_teams/typeonce.py" bash "$DEPLOY/scripts/overnight/install-skill-scripts.sh" "$skill" 2>&1 | tee -a "$dlog" \
        || say "skill pane scripts NOT installed (see $dlog)"
    fi
    # START-CHAIN I10: note what the services now stand on (uv, Python, Neo4j, tmux, tailscale, Claude Code). Never fails a deploy.
    ( cd "$DEPLOY" && uv run --frozen --no-dev python -m ops versions 2>&1 | grep '^versions:' | tee -a "$dlog" ) || true
    # RULES.md pipeline_hygiene: the cards named by what just went live are complete. Never fails a deploy that is already live.
    if [ -n "$prev" ] && [ "$prev" != "$want" ] && git -C "$REPO" merge-base --is-ancestor "$prev" "$want"; then
      "$DEPLOY/scripts/prod.sh" hub pipeline-refs deployed --repo "$MAIN" --range "$prev..$want" 2>&1 | tee -a "$dlog" \
        || say "pipeline cards NOT updated (see $dlog)"
    else
      # CARD-TRUTH: a re-run of the same sha (or a first deploy) has no range to read, but the cards still follow git: derive anyway
      "$DEPLOY/scripts/prod.sh" hub pipeline-derive 2>&1 | tee -a "$dlog" || say "pipeline cards NOT updated (see $dlog)"
    fi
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
  set)
    [ "$#" -eq 2 ] || die "usage: prod.sh set KEY VALUE"
    ops set "$1" "$2"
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
    sed -n "2,20p" "$0" | sed 's/^# \{0,1\}//'
    exit 2
    ;;
esac
