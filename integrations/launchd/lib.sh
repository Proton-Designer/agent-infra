# shellcheck shell=bash
# Shared launchd helper, sourced by every installer (TASK-071). Needs bash; the caller sets nothing but may override:
#   LAUNCHCTL (default launchctl), LAUNCHD_GONE_S (25: wait for the old job to disappear; launchd's own exit timeout is 5 s here), LAUNCHD_TRIES (3 bootstrap tries),
#   LAUNCHD_POLL_S (1: pause between polls/tries), LAUNCHD_VERIFY_S (5: wait for state running / a pid),
#   LAUNCHD_FREE_PORTS ("8700 8720": loopback ports that must be free before bootstrap), LAUNCHD_FREE_PORTS_S (30),
#   LAUNCHD_PORT_PROBE (tests: a command that exits 0 when the port given as $1 is busy), CURL (curl),
#   LAUNCHD_GONE_PATTERN (a pgrep -f pattern, e.g. 'org\.neo4j\.server': the PROCESS must be gone too, not just the job and its
#   ports) + LAUNCHD_PROC_GONE_S (60) + PGREP (pgrep).
#
#   launchd_reload <label> <plist> [--scheduled]
#     1. bootout (a job that is not loaded is fine)
#     2. wait until `launchctl print` no longer knows the label (<= LAUNCHD_GONE_S, default 25 s: a job that ignores SIGTERM is killed by launchd after its exit timeout), else fail: bootstrap right after a
#        bootout while the job is still torn down is the live "Bootstrap failed: 5: Input/output error" (2026-11-22)
#     3. bootstrap, up to LAUNCHD_TRIES times; "already loaded/bootstrapped" counts as success
#     4. verify: the label must be loaded; unless --scheduled (a calendar job that only runs at its time) it should also be
#        running (state = running / a pid). Loaded but not running only WARNS (a worker without its Keychain item exits at
#        once; the install itself is fine), it does not fail.
#   With LAUNCHD_FREE_PORTS set, step 2b waits (<= LAUNCHD_FREE_PORTS_S) until nothing listens on those ports: the old process
#   keeps its sockets for a moment after the job is gone, and a new hub that starts into them dies with Errno 48 and crash-loops
#   under KeepAlive (2026-11-22 20:11, kickstart -k). It never kills anything: a port held by a stranger is a clear failure.
#   With LAUNCHD_GONE_PATTERN set, step 2c also waits until no process matches it: a JVM closes its sockets BEFORE it releases
#   its store lock and exits, and `launchctl bootout` returns before the process is gone, so a start in that window dies on the
#   lock and respawns (the 2026-11-22 Neo4j outage; TASK-052b/099).
#   With LAUNCHD_REAP=1, step 2 also covers the job's process tree as it was before the bootout: whatever of it is still alive
#   LAUNCHD_REAP_S (5) after the job is gone is killed (SIGKILL, by exact pid, said on stderr), and one that survives that fails
#   the reload. launchd drops the job while grandchildren live on, holding memory and connections (BRAIN-MCP-ORPHANS).
#   Returns 0, or 1 with one clear line on stderr: the service has been booted out and is now NOT running (step 1 already
#   happened), plus the exact manual command. ("already" in a bootstrap error counts as success because step 2 proved the old
#   job was gone; the loaded check in step 4 still has to hold. A bootout that fails for any reason is ignored: step 2 decides.)
# ---- One macOS tool each, with a stand-in where that tool does not exist (Linux: a cloud container runs these scripts in the tests).
# Where the macOS tool is there it is called exactly as before; the stand-ins do the same work for real and fail when it fails.

# plist_lint <file>: 0 when the file is a readable property list.
plist_lint() {
  if command -v plutil >/dev/null 2>&1; then plutil -lint "$1"; return; fi
  python3 -I -c 'import plistlib, sys; plistlib.load(open(sys.argv[1], "rb"))' "$1"
}

# plist_raw <file> <key>: a top-level value as `plutil -extract <key> raw` prints it (a dict: its keys, a list: its length); 1 when it is not there.
plist_raw() {
  if command -v plutil >/dev/null 2>&1; then plutil -extract "$2" raw -o - "$1"; return; fi
  python3 -I -c '
import plistlib, sys
v = plistlib.load(open(sys.argv[1], "rb"))
v = v[sys.argv[2]] if sys.argv[2] in v else sys.exit("no value at that key path: " + sys.argv[2])
print(str(v).lower() if isinstance(v, bool) else "\n".join(sorted(v)) if isinstance(v, dict) else len(v) if isinstance(v, list) else v)' "$1" "$2"
}

# file_mode <path>: the user, group and other permission bits in octal (700).
file_mode() {
  local m
  case "$OSTYPE" in darwin*) stat -f '%Lp' "$1"; return ;; esac
  m="$(stat -c '%a' "$1")" || return 1
  printf '%o\n' "$((8#$m & 8#777))"
}

# file_time <path> <format>: when the file was last changed, local time, as `date` writes that format (%Y-%m-%d). GNU date reads a
# file after -r as the Mac's does.
file_time() {
  date -r "$1" "+$2"
}

# epoch_today_at <epoch> <hour>: the epoch of <hour>:00:00 local time on the day <epoch> falls on.
epoch_today_at() {
  case "$OSTYPE" in darwin*) date -j -r "$1" -v"$2"H -v0M -v0S +%s; return ;; esac
  python3 -I -c 'import sys; from datetime import datetime as d; print(int(d.fromtimestamp(int(sys.argv[1])).replace(hour=int(sys.argv[2] or 0), minute=0, second=0, fold=0).timestamp()))' "$1" "$2"
}

# epoch_of_start <"Mon Nov 24 12:00:00 2026">: the epoch of a start time as `ps -o lstart=` prints it (C locale, local time).
epoch_of_start() {
  case "$OSTYPE" in darwin*) LC_ALL=C date -j -f '%a %b %e %T %Y' "$1" +%s; return ;; esac
  python3 -I -c 'import sys, time; print(int(time.mktime(time.strptime(sys.argv[1], "%a %b %d %H:%M:%S %Y"))))' "$1"
}

# True (0) when something listens on 127.0.0.1:$1.
launchd_port_busy() {
  if [ -n "${LAUNCHD_PORT_PROBE:-}" ]; then "$LAUNCHD_PORT_PROBE" "$1"; return; fi
  (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null
}

# launchd_wait_ports <label> <plist> <port>...: wait until all are free. Returns 1 (message on stderr) on timeout.
launchd_wait_ports() {
  local label="$1" plist="$2"; shift 2
  local dom="gui/$(id -u)" secs="${LAUNCHD_FREE_PORTS_S:-30}" poll="${LAUNCHD_POLL_S:-1}" p end busy
  end=$((SECONDS + secs))
  while true; do
    busy=""
    for p in "$@"; do launchd_port_busy "$p" && busy="$busy $p"; done
    [ -z "$busy" ] && return 0
    if [ "$SECONDS" -ge "$end" ]; then
      echo "launchd_reload: port(s)${busy} on 127.0.0.1 still held ${secs}s after $label was booted out: $label is NOT running. Who holds it: lsof -nP -iTCP:${busy# } -sTCP:LISTEN . Once it is free: launchctl bootstrap $dom $plist" >&2
      return 1
    fi
    sleep "$poll"
  done
}

# launchd_wait_healthy <label> <url> [timeout_s]: wait for HTTP 200 from <url> (default 60 s). Returns 1 with a clear message.
launchd_wait_healthy() {
  local label="$1" url="$2" secs="${3:-${LAUNCHD_HEALTHY_S:-60}}" poll="${LAUNCHD_POLL_S:-1}" end svc="${1#com.agent-infra.}"
  end=$((SECONDS + secs))
  while ! "${CURL:-curl}" -fsS -o /dev/null --max-time 2 "$url" >/dev/null 2>&1; do
    if [ "$SECONDS" -ge "$end" ]; then
      echo "launchd_reload: $label did not answer $url within ${secs}s: it is NOT serving (loaded but not healthy, or crash-looping). See ~/Library/Logs/agent-infra/$svc.err.log, then: scripts/prod.sh restart $svc" >&2
      return 1
    fi
    sleep "$poll"
  done
}

# launchd_wait_proc_gone <label> <plist> <pgrep -f pattern>: wait until no process matches. Returns 1 (message) on timeout.
launchd_wait_proc_gone() {
  local label="$1" plist="$2" pat="$3" dom="gui/$(id -u)" secs="${LAUNCHD_PROC_GONE_S:-60}" poll="${LAUNCHD_POLL_S:-1}" end
  end=$((SECONDS + secs))
  while "${PGREP:-pgrep}" -f "$pat" >/dev/null 2>&1; do
    if [ "$SECONDS" -ge "$end" ]; then
      echo "launchd_reload: a process matching '$pat' is still running ${secs}s after $label was booted out: $label is NOT running. See what holds it: pgrep -fl '$pat' (a second copy started by something else?). Once it has exited: launchctl bootstrap $dom $plist" >&2
      return 1
    fi
    sleep "$poll"
  done
}

# launchd_wait_listening <label> <port> [timeout_s]: wait until something listens on 127.0.0.1:<port> (default 90 s).
launchd_wait_listening() {
  local label="$1" port="$2" secs="${3:-${LAUNCHD_HEALTHY_S:-90}}" poll="${LAUNCHD_POLL_S:-1}" end svc="${1#com.agent-infra.}"
  end=$((SECONDS + secs))
  until launchd_port_busy "$port"; do
    if [ "$SECONDS" -ge "$end" ]; then
      echo "launchd_reload: nothing listens on 127.0.0.1:$port ${secs}s after $label started: it is NOT serving. See ~/Library/Logs/agent-infra/$svc.log, then: scripts/prod.sh restart $svc" >&2
      return 1
    fi
    sleep "$poll"
  done
}

# "pid|start time" of process $1 and every descendant, one per line. The start time keeps a reused pid from being mistaken.
launchd_tree() {
  local p started
  ps -axo pid=,ppid= | awk -v root="$1" '{ up[$1] = $2 } END { for (x in up) { y = x; for (i = 0; i < 64 && y != ""; i++) { if (y == root) { print x; break } y = up[y] } } }' |
    while read -r p; do
      started="$(ps -o lstart= -p "$p" 2>/dev/null)" || continue
      printf '%s|%s\n' "$p" "$started"
    done
}

# The pids of a launchd_tree listing that are still that same running (not zombie) process.
launchd_alive() {
  local p started now
  while IFS='|' read -r p started; do
    [ -n "$p" ] || continue
    now="$(ps -o stat=,lstart= -p "$p" 2>/dev/null)" || continue
    case "$now" in Z*) continue ;; esac
    case "$now" in *"$started"*) printf '%s ' "$p" ;; esac
  done <<<"$1"
}

# launchd_reap <label> <plist> <tree>: wait for the old job's processes, kill what remains. Returns 1 if one survives that.
launchd_reap() {
  local label="$1" plist="$2" tree="$3" dom="gui/$(id -u)" secs="${LAUNCHD_REAP_S:-5}" poll="${LAUNCHD_POLL_S:-1}" end left p killed=""
  end=$((SECONDS + secs))
  while true; do
    left="$(launchd_alive "$tree")"
    [ -z "$left" ] && return 0
    if [ "$SECONDS" -ge "$end" ]; then
      [ -n "$killed" ] && break
      echo "launchd_reload: WARNING: $label left processes behind ${secs}s after its bootout: killing pids ${left% }" >&2
      for p in $left; do kill -KILL "$p" 2>/dev/null || true; done
      killed=1
      end=$((SECONDS + 5))
    fi
    sleep "$poll"
  done
  echo "launchd_reload: pids ${left% } of the old $label survived SIGKILL: $label is NOT running. Once they are gone: launchctl bootstrap $dom $plist" >&2
  return 1
}

# launchd_recorded LABEL: "pid|start" of what ops/supervise.py wrote down for this service and is still alive, also what no
# longer hangs under the job (a service whose wrapper was killed alone keeps the port).
launchd_recorded() {
  local record p started
  # a stranger's ".hub" label (the drill's copy) without its own data folder must never find the live hub's record
  [[ "$1" == com.agent-infra.* ]] || [ -n "${AGENT_INFRA_DATA:-}" ] || return 0
  record="${AGENT_INFRA_DATA:-$HOME/Library/Application Support/agent-infra}/run/${1##*.}.json"  # the service: the label's last part, whatever stands before it
  [ -f "$record" ] || return 0
  python3 -I -S "$(dirname "${BASH_SOURCE[0]}")/../../ops/supervise.py" --members "$record" 2>/dev/null |
    while read -r p; do
      started="$(ps -o lstart= -p "$p" 2>/dev/null)" || continue
      printf '%s|%s\n' "$p" "$started"
    done
}

# launchd_off VERB LABEL [...]: the off-note of a job (ops/offnote.py). Never stops what called it.
launchd_off() {
  python3 -I -S "$(dirname "${BASH_SOURCE[0]}")/../../ops/offnote.py" "$@" --pid "$$" >/dev/null 2>&1 || true
}

# launchd_reload LABEL PLIST [--scheduled]: bootout and bootstrap, with an off-note around it: removed after a good start, and
# left as "should run" after a bad one (LAUNCHD_WHY says what the reload is for).
launchd_reload() {
  local rc=0
  launchd_off write "$1" --until +600 --why "${LAUNCHD_WHY:-reload}"
  launchd_swap "$@" || rc=$?
  if [ "$rc" = 0 ]; then launchd_off clear "$1"; else launchd_off write "$1" --until now --why "the reload failed"; fi
  return "$rc"
}

launchd_swap() {
  local label="$1" plist="$2" mode="${3:-}" lc="${LAUNCHCTL:-launchctl}"
  local dom="gui/$(id -u)" gone_s="${LAUNCHD_GONE_S:-25}" tries="${LAUNCHD_TRIES:-3}" poll="${LAUNCHD_POLL_S:-1}" vs="${LAUNCHD_VERIFY_S:-5}"
  local i out end p pid tree="" recorded=""
  if [ -n "${LAUNCHD_REAP:-}" ]; then
    pid="$("$lc" print "$dom/$label" 2>/dev/null | sed -n 's/^[[:space:]]*pid = \([0-9][0-9]*\).*/\1/p' | head -1)" || pid=""
    # never pid 1 or 0: their "tree" is every process on the machine
    [ -z "$pid" ] || [ "$pid" -le 1 ] || tree="$(launchd_tree "$pid")"
    recorded="$(launchd_recorded "$label")"
    tree="$(printf '%s\n%s' "$tree" "$recorded" | sed '/^$/d')"
  fi
  "$lc" bootout "$dom/$label" >/dev/null 2>&1 || true
  end=$((SECONDS + gone_s))
  while "$lc" print "$dom/$label" >/dev/null 2>&1; do
    if [ "$SECONDS" -ge "$end" ]; then
      echo "launchd_reload: $label is still loaded ${gone_s}s after bootout and is now NOT running (it was booted out): once it is gone run 'launchctl bootstrap $dom $plist' (check: 'launchctl print $dom/$label'), or kill it: 'launchctl kill KILL $dom/$label'" >&2
      return 1
    fi
    sleep "$poll"
  done
  # a service left without its wrapper got no signal from the bootout: ask it to stop before the reap kills it
  for p in $(launchd_alive "$recorded"); do kill -TERM "$p" 2>/dev/null || true; done
  if [ -n "$tree" ]; then
    launchd_reap "$label" "$plist" "$tree" || return 1
  fi
  if [ -n "${LAUNCHD_GONE_PATTERN:-}" ]; then
    launchd_wait_proc_gone "$label" "$plist" "$LAUNCHD_GONE_PATTERN" || return 1
  fi
  if [ -n "${LAUNCHD_FREE_PORTS:-}" ]; then
    # shellcheck disable=SC2086  # a space-separated list of ports
    launchd_wait_ports "$label" "$plist" $LAUNCHD_FREE_PORTS || return 1
  fi
  out=""
  for ((i = 1; i <= tries; i++)); do
    if out="$("$lc" bootstrap "$dom" "$plist" 2>&1)"; then out=""; break; fi
    case "$out" in *[Aa]lready*) out=""; break ;; esac
    [ "$i" -lt "$tries" ] && sleep "$poll"
  done
  if [ -n "$out" ]; then
    echo "launchd_reload: bootstrap of $label failed $tries times (last: ${out//$'\n'/ }): $label is now NOT running: run 'launchctl bootstrap $dom $plist' by hand" >&2
    return 1
  fi
  "$lc" print "$dom/$label" >/dev/null 2>&1 || { echo "launchd_reload: $label is not loaded after bootstrap and is NOT running: run 'launchctl bootstrap $dom $plist', then 'launchctl print $dom/$label'" >&2; return 1; }
  [ "$mode" = --scheduled ] && return 0
  end=$((SECONDS + vs))
  while true; do
    out="$("$lc" print "$dom/$label" 2>/dev/null || true)"
    case "$out" in *"state = running"* | *"pid = "*) return 0 ;; esac
    [ "$SECONDS" -lt "$end" ] || break
    sleep "$poll"
  done
  echo "launchd_reload: warning: $label is loaded but not running after ${vs}s (see its log in ~/Library/Logs/agent-infra/)" >&2
  return 0
}
