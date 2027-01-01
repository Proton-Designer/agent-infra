#!/usr/bin/env bash
# Restart what hangs. launchd restarts a service that EXITS (KeepAlive); one that is alive but answers nothing stays so until
# somebody restarts it. Run every 60 s by launchd (integrations/launchd/install-watchdog.sh).
#
#   scripts/watchdog.sh          one check
#   scripts/watchdog.sh report   the mode and what it did, or would have done
#
# HUB_WATCHDOG (environment or prod.env, read and never sourced), read at every check:
#   observe (unset, or anything else)  restarts NOTHING and sends nothing: it writes "would restart X, because Y"
#   on                                 restarts, and after the cap tells Ayman on HUB_HEARTBEAT_NTFY, once per outage
#   off                                does nothing
#
#   - asks the hub (/readyz), brain-mcp and the indexer (/healthz). ANY HTTP answer, 503 too, counts as alive: an outside fault
#     (Google, a full disk) is no reason to restart. One exception: a hub that says one of its loops has ENDED, because nothing
#     but a restart starts that loop again.
#   - 5 checks in a row (about 5 minutes) without an answer: `launchctl kill SIGTERM` the job, and KeepAlive starts it again
#     (ops/supervise.py kills what does not stop).
#   - never while a deploy or `prod.sh restart` is under way, in the first 10 minutes after a boot, or for a job that is not
#     loaded (stopped on purpose). Each of these starts the count again.
#   - at most 2 restarts of one service per hour, then it stops.
#
# Env overrides (tests): LAUNCHCTL, SYSCTL, CURL, AGENT_INFRA_DATA, WATCHDOG_TIMEOUT_S, WATCHDOG_{HUB,BRAIN,INDEXER}_URL.
set -uo pipefail
LAUNCHCTL="${LAUNCHCTL:-launchctl}"
SYSCTL="${SYSCTL:-/usr/sbin/sysctl}"
CURL="${CURL:-curl}"
DATA="${AGENT_INFRA_DATA:-$HOME/Library/Application Support/agent-infra}"
STATE="$DATA/watchdog"
TIMEOUT="${WATCHDOG_TIMEOUT_S:-10}"
SILENT=5
MAX_PER_HOUR=2
BOOT_GRACE_S=600
MARK_MAX_MIN=60 # a lock older than this was left behind: it must not switch the watchdog off for ever

setting() { # setting NAME: the environment wins, else the last NAME= line of prod.env, quotes stripped
  local v="${!1:-}"
  if [ -z "$v" ] && [ -r "$DATA/prod.env" ]; then
    v="$(sed -n "s/^$1=//p" "$DATA/prod.env" | tail -n 1 | tr -d "\"'")"
  fi
  printf '%s' "$v"
}

mode="$(setting HUB_WATCHDOG)"
case "$mode" in on | off) ;; *) mode=observe ;; esac

if [ "${1:-}" = report ]; then
  echo "watchdog mode: $mode"
  if [ -s "$STATE/events" ]; then tail -n 40 "$STATE/events"; else echo "nothing: no service was found hung"; fi
  exit 0
fi
[ "$mode" != off ] || exit 0

mkdir -p "$STATE" && chmod 700 "$STATE" || exit 1

say() { # to the log, and kept for `report`
  local line
  line="$(date -u +%Y-%m-%dT%H:%M:%SZ) [$mode] $*"
  printf 'watchdog: %s\n' "$line" >&2
  printf '%s\n' "$line" >>"$STATE/events"
  if [ "$(wc -l <"$STATE/events")" -gt 500 ]; then
    tail -n 300 "$STATE/events" >"$STATE/events.tmp" && mv "$STATE/events.tmp" "$STATE/events"
  fi
}

forget() { # forget NAME KIND: drop one of this script's own marker files
  rm -f -- "${STATE:?}/${1:?}.${2:?}"
}

# expected_silence: true while a service may well not answer
expected_silence() {
  local boot rc=0
  [ -z "$(find "$DATA/restart.lock" -maxdepth 0 -mmin "-$MARK_MAX_MIN" 2>/dev/null)" ] || return 0
  # a deploy at work holds a lock (ops/hold.py), so one that was killed does not keep this quiet
  python3 -I -S "$(dirname "$0")/../ops/hold.py" deploying "$DATA" --max-min "$MARK_MAX_MIN" >/dev/null 2>&1 || rc=$?
  [ "$rc" != 0 ] || return 0
  [ "$rc" = 1 ] || [ -z "$(find "$DATA/deploy.lock" -maxdepth 0 -mmin "-$MARK_MAX_MIN" 2>/dev/null)" ] || return 0 # it could not run: the folder decides
  boot="$("$SYSCTL" -n kern.boottime 2>/dev/null | sed -n 's/^{ sec = \([0-9][0-9]*\).*/\1/p')"
  [ -n "$boot" ] && [ $(($(date +%s) - boot)) -lt "$BOOT_GRACE_S" ]
}

# answers NAME URL: false, with the reason in $why, when nothing came back in time or the hub says that a loop of it has ended
answers() {
  local out
  out="$("$CURL" -q -s --max-time "$TIMEOUT" --noproxy '127.0.0.1' -w '\n%{http_code}' "$2" 2>/dev/null)"
  case "${out##*$'\n'}" in '' | 000) why="it has not answered $SILENT checks in a row" && return 1 ;; esac
  if [ "$1" = hub ]; then
    case "$out" in *'"ended":true'*) why="one of its background loops has ended" && return 1 ;; esac
  fi
  return 0
}

# tell TEXT: Ayman's own alarm topic (the heartbeat's); the URL goes to curl on stdin, so it does not show in `ps`
tell() {
  local url
  url="$(setting HUB_HEARTBEAT_NTFY)"
  case "$url" in '' | *'"'* | *'\'*) return 1 ;; esac
  printf 'url = "%s"\nheader = "Title: agent-infra needs you"\ndata = "%s"\n' "$url" "$1" |
    "$CURL" -q -s -f -o /dev/null --max-time "$TIMEOUT" --noproxy '127.0.0.1' -K - 2>/dev/null
}

check() { # check NAME URL
  local name="$1" label="com.agent-infra.$1" job n now recent t why=""
  job="gui/$(id -u)/$label"
  if [ "$quiet" = 1 ] || ! "$LAUNCHCTL" print "$job" >/dev/null 2>&1; then
    forget "$name" silent
    return 0
  fi
  if answers "$name" "$2"; then
    forget "$name" silent
    forget "$name" gave_up
    return 0
  fi
  n="$(cat "$STATE/$name.silent" 2>/dev/null || echo 0)"
  case "$n" in '' | *[!0-9]*) n=0 ;; esac
  n=$((n + 1))
  echo "$n" >"$STATE/$name.silent"
  [ "$n" -ge "$SILENT" ] || return 0

  now="$(date +%s)"
  recent=""
  for t in $(cat "$STATE/$name.restarts" 2>/dev/null); do
    case "$t" in *[!0-9]*) continue ;; esac
    [ $((now - t)) -ge 3600 ] || recent="$recent$t "
  done
  if [ "$(echo "$recent" | wc -w)" -ge "$MAX_PER_HOUR" ]; then
    [ ! -e "$STATE/$name.gave_up" ] || return 0
    if [ "$mode" = on ]; then
      say "giving up on $name: $why, after $MAX_PER_HOUR restarts in an hour"
      tell "$name on the Mac Mini stays broken after $MAX_PER_HOUR restarts in an hour." ||
        { say "the alert about $name could not be sent" && return 0; }
      # as heartbeat.sh does: the hub reads this once it is back, records the alarm and counts it against the day's push budget
      mkdir -p "$DATA/heartbeat" && echo "$now ${name%%-*}" >>"$DATA/heartbeat/alerts"
    else
      say "would give up on $name and alert: $why, after $MAX_PER_HOUR restarts in an hour"
    fi
    : >"$STATE/$name.gave_up"
    return 0
  fi
  echo "$recent$now" >"$STATE/$name.restarts"
  forget "$name" silent
  if [ "$mode" = on ]; then
    say "restarting $name, because $why"
    "$LAUNCHCTL" kill SIGTERM "$job" || say "$name: launchctl could not signal it"
  else
    say "would restart $name, because $why"
  fi
}

quiet=0
! expected_silence || quiet=1
check hub "${WATCHDOG_HUB_URL:-http://127.0.0.1:8700/readyz}"
check brain-mcp "${WATCHDOG_BRAIN_URL:-http://127.0.0.1:8710/healthz}"
check brain-indexer "${WATCHDOG_INDEXER_URL:-http://127.0.0.1:8711/healthz}"
exit 0
