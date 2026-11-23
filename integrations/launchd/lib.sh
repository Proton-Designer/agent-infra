# shellcheck shell=bash
# Shared launchd helper, sourced by every installer (TASK-071). Needs bash; the caller sets nothing but may override:
#   LAUNCHCTL (default launchctl), LAUNCHD_GONE_S (10: wait for the old job to disappear), LAUNCHD_TRIES (3 bootstrap tries),
#   LAUNCHD_POLL_S (1: pause between polls/tries), LAUNCHD_VERIFY_S (5: wait for state running / a pid).
#
#   launchd_reload <label> <plist> [--scheduled]
#     1. bootout (a job that is not loaded is fine)
#     2. wait until `launchctl print` no longer knows the label (<= LAUNCHD_GONE_S), else fail: bootstrap right after a
#        bootout while the job is still torn down is the live "Bootstrap failed: 5: Input/output error" (2026-11-22)
#     3. bootstrap, up to LAUNCHD_TRIES times; "already loaded/bootstrapped" counts as success
#     4. verify: the label must be loaded; unless --scheduled (a calendar job that only runs at its time) it should also be
#        running (state = running / a pid). Loaded but not running only WARNS (a worker without its Keychain item exits at
#        once; the install itself is fine), it does not fail.
#   Returns 0, or 1 with one clear line on stderr naming the label and the manual command.
launchd_reload() {
  local label="$1" plist="$2" mode="${3:-}" lc="${LAUNCHCTL:-launchctl}"
  local dom="gui/$(id -u)" gone_s="${LAUNCHD_GONE_S:-10}" tries="${LAUNCHD_TRIES:-3}" poll="${LAUNCHD_POLL_S:-1}" vs="${LAUNCHD_VERIFY_S:-5}"
  local i out end
  "$lc" bootout "$dom/$label" >/dev/null 2>&1 || true
  end=$((SECONDS + gone_s))
  while "$lc" print "$dom/$label" >/dev/null 2>&1; do
    if [ "$SECONDS" -ge "$end" ]; then
      echo "launchd_reload: $label is still loaded ${gone_s}s after bootout: run 'launchctl bootout $dom/$label', wait, then rerun" >&2
      return 1
    fi
    sleep "$poll"
  done
  out=""
  for ((i = 1; i <= tries; i++)); do
    if out="$("$lc" bootstrap "$dom" "$plist" 2>&1)"; then out=""; break; fi
    case "$out" in *[Aa]lready*) out=""; break ;; esac
    [ "$i" -lt "$tries" ] && sleep "$poll"
  done
  if [ -n "$out" ]; then
    echo "launchd_reload: bootstrap of $label failed $tries times (last: ${out//$'\n'/ }): run 'launchctl bootstrap $dom $plist' by hand" >&2
    return 1
  fi
  "$lc" print "$dom/$label" >/dev/null 2>&1 || { echo "launchd_reload: $label is not loaded after bootstrap: run 'launchctl print $dom/$label'" >&2; return 1; }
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
