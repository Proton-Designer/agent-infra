#!/usr/bin/env bash
# DEPLOY-RESTARTS-ALL: a long-running job keeps the code it started with. hub-node ran three-week-old code because a deploy only
# reloaded the jobs whose plist still named the dev tree.
#   scripts/stale-code.sh list    the KeepAlive com.agent-infra.* jobs that run from the deploy dir (what a deploy must restart)
#   scripts/stale-code.sh         check them: exit 1 when one is running code from before the deploy dir last moved, or is loaded
#                                 and not running. A job that is not loaded is only said. Nothing deployed yet = exit 0.
# The deploy time is the deploy dir's own HEAD reflog (written by every checkout there), so there is no stamp file to go wrong.
# Env (tests): AGENT_INFRA_DATA, AGENT_INFRA_DEPLOY, AGENT_INFRA_AGENTS, LAUNCHCTL, PS.
set -uo pipefail
# shellcheck source=../integrations/launchd/lib.sh
. "$(dirname "$0")/../integrations/launchd/lib.sh" || { echo "stale code: CANNOT TELL: integrations/launchd/lib.sh is not beside scripts/" >&2; exit 1; }
DATA="${AGENT_INFRA_DATA:-$HOME/Library/Application Support/agent-infra}"
DEPLOY="${AGENT_INFRA_DEPLOY:-$DATA/deploy}"
AGENTS="${AGENT_INFRA_AGENTS:-$HOME/Library/LaunchAgents}"

runs_deploy() { # a mention of the deploy dir that ends at a path boundary (not .../deploy.lock)
  grep -qF -e "$DEPLOY/" -e "$DEPLOY<" -e "$DEPLOY\"" -e "$DEPLOY'" "$1"
}
long_running() {
  local pl
  for pl in "$AGENTS"/com.agent-infra.*.plist; do
    [ -f "$pl" ] && runs_deploy "$pl" || continue
    case "$(plist_raw "$pl" KeepAlive 2>/dev/null)" in ""|false) continue ;; esac
    pl="${pl##*/com.agent-infra.}"; echo "${pl%.plist}"
  done
}

if [ "${1:-}" = list ]; then long_running; exit 0; fi
[ -e "$DEPLOY/.git" ] || { echo "stale code: nothing is deployed yet"; exit 0; }
since="$(git -C "$DEPLOY" log -g -1 --date=unix --format=%gd HEAD 2>/dev/null | sed -n 's/.*@{\([0-9]*\)}.*/\1/p')"
[ -n "$since" ] || { echo "stale code: CANNOT TELL when $DEPLOY was deployed"; exit 1; }
bad=0
for u in $(long_running); do
  if ! info="$("${LAUNCHCTL:-launchctl}" print "gui/$(id -u)/com.agent-infra.$u" 2>/dev/null)"; then echo "stale code: $u is not loaded"; continue; fi
  pid="$(printf '%s\n' "$info" | sed -n 's/^[[:space:]]*pid = \([0-9][0-9]*\).*/\1/p' | head -1)"
  [ -n "$pid" ] || { echo "stale code: $u is loaded but NOT running"; bad=1; continue; }
  started="$(LC_ALL=C "${PS:-ps}" -o lstart= -p "$pid" 2>/dev/null)"
  at="$(epoch_of_start "$(echo "$started" | xargs)" 2>/dev/null)" || at=""
  [ -n "$at" ] || { echo "stale code: CANNOT TELL when $u (pid $pid) started"; bad=1; continue; }
  if [ "$at" -lt "$since" ]; then
    echo "stale code: $u (pid $pid) started before the deploy: it runs OLD code (scripts/prod.sh deploy restarts it)"; bad=1
  fi
done
[ "$bad" != 0 ] || echo "stale code: none"
exit "$bad"
