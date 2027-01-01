#!/usr/bin/env bash
# Dead man's switch, local half (TASK-238, Comms v2 1.5). Run every 60 s by launchd (integrations/launchd/install-heartbeat.sh).
#
#   1. a REAL round trip: GET /v1/inbox/peek on the hub with the heartbeat identity's token (authentication + database), 200
#      within 5 s, then brain-mcp's /healthz.
#   2. only when both answer: ping HUB_HEARTBEAT_URL (a Healthchecks.io-style URL). The off-site service raises the alarm when the
#      pings STOP, so a dead hub, a dead Mac and a dead network are all covered.
#   3. after 3 failed checks in a row: one line to HUB_HEARTBEAT_NTFY, a separate ntfy topic URL, never through the hub. Said once
#      per outage. With HUB_DEADMAN=on (docs/runbooks/off-site-alarm.md) a dead hub is left to that alarm, so it rings once, but only
#      while the hub's /readyz said that the alarm is armed; the Brain is still told from here.
#
# Off by default: with neither HUB_HEARTBEAT_URL nor HUB_HEARTBEAT_NTFY set it does nothing. Both come from the environment or from
# prod.env (they are read, never sourced). The token is in the Keychain (item agent-hub-heartbeat, account heartbeat). Token and
# URLs reach curl on stdin, so none of them shows in `ps`; nothing here prints them. The alert carries no hub content.
# Exit 0 = healthy or off, 1 = a check or the ping failed, 2 = not set up (no token).
# Env overrides (tests): CURL, SECURITY, MEMORY_PRESSURE, AGENT_INFRA_DATA, HUB_HEARTBEAT_HUB_URL, HUB_HEARTBEAT_BRAIN_URL.
set -uo pipefail
CURL="${CURL:-curl}"; SECURITY="${SECURITY:-security}"; MEMORY_PRESSURE="${MEMORY_PRESSURE:-memory_pressure}"
DATA="${AGENT_INFRA_DATA:-$HOME/Library/Application Support/agent-infra}"
HUB="${HUB_HEARTBEAT_HUB_URL:-http://127.0.0.1:8700}"
BRAIN="${HUB_HEARTBEAT_BRAIN_URL:-http://127.0.0.1:8710/healthz}"
FAILS_BEFORE_ALERT=3
FAILS_WHILE_READY=10
STATE="$DATA/heartbeat"

setting() {  # setting NAME: the environment wins, else the last NAME= line of prod.env, quotes stripped
  local v="${!1:-}"
  if [ -z "$v" ] && [ -r "$DATA/prod.env" ]; then
    v="$(sed -n "s/^$1=//p" "$DATA/prod.env" | tail -n 1)"
    v="${v%\"}"; v="${v#\"}"; v="${v%\'}"; v="${v#\'}"
  fi
  printf '%s' "$v"
}
PING_URL="$(setting HUB_HEARTBEAT_URL)"
NTFY_URL="$(setting HUB_HEARTBEAT_NTFY)"
[ -n "$PING_URL$NTFY_URL" ] || exit 0

TOKEN="${HUB_TOKEN_HEARTBEAT:-}"
[ -n "$TOKEN" ] || TOKEN="$("$SECURITY" find-generic-password -a heartbeat -s agent-hub-heartbeat -w 2>/dev/null || true)"
if [ -z "$TOKEN" ]; then
  echo "heartbeat: not set up: no Keychain item agent-hub-heartbeat. Run integrations/launchd/install-heartbeat.sh" >&2
  exit 2
fi
case "$TOKEN$PING_URL$NTFY_URL" in  # they are written into a curl config on stdin: nothing that could end a quoted value
  *'"'* | *'\'* | *$'\n'*) echo "heartbeat: a token or URL holds a quote, backslash or newline: refusing" >&2; exit 2 ;;
esac

# request URL [config line...]: prints nothing; succeeds only on HTTP 200 within the time limit
request() {
  local url="$1" code; shift
  code="$(
    {
      printf 'url = "%s"\n' "$url"
      local line
      for line in "$@"; do printf '%s\n' "$line"; done
    } | "$CURL" -q -sS -o /dev/null -w '%{http_code}' --max-time 5 --noproxy '127.0.0.1' -K - 2>/dev/null
  )" || return 1
  [ "$code" = 200 ]
}

mkdir -p "$STATE" && chmod 700 "$STATE"
fails="$(cat "$STATE/fails" 2>/dev/null || echo 0)"
case "$fails" in '' | *[!0-9]*) fails=0 ;; esac

# SAY: a sentence left in run/say/<name>.txt (ops/dbguard.py, ops/backup.py) is sent once, whatever the hub does; a new text again
if [ -n "$NTFY_URL" ]; then
  for f in "$STATE"/said-*; do  # taken back: the same fault later is a new one
    [ ! -e "$f" ] || [ -e "$DATA/run/say/${f##*/said-}.txt" ] || rm -f "$f"
  done
  for f in "$DATA"/run/say/*.txt; do
    [ -s "$f" ] || continue
    said="$STATE/said-$(basename "$f" .txt)"
    cmp -s "$f" "$said" && continue
    text="$(head -c 400 "$f" | tr -d '"\\\r' | tr '\n' ' ')"
    if request "$NTFY_URL" "header = \"Title: Agent Hub needs a look\"" "data = \"$text\""; then
      cp "$f" "$said"
      echo "$(date +%s) say:$(basename "$f" .txt) $text" >>"$STATE/alerts"  # the hub records it, as the line at the end of this file
    else echo "heartbeat: $(basename "$f" .txt): could not be sent; trying again next run" >&2; fi
  done
fi

what=""
request "$HUB/v1/inbox/peek" "header = \"Authorization: Bearer $TOKEN\"" || what="hub"
request "$BRAIN" || what="${what:+$what and }brain"

# One alarm for one fault. A hub that is gone cannot answer: what it said last holds then.
ready=""
if [ "$(setting HUB_DEADMAN)" = on ]; then
  ready="$(printf 'url = "%s"\n' "$HUB/readyz" | "$CURL" -q -s --max-time 5 --noproxy '127.0.0.1' -K - 2>/dev/null)" || ready=""
  case "$ready" in
    '') ;;
    *'"off_site_alarm":"off-site alarm'*) : >"$STATE/offsite" ;;
    *) rm -f "$STATE/offsite" ;;
  esac
else
  rm -f "$STATE/offsite"
fi

if [ -z "$what" ]; then
  rm -f "$STATE/alerted"
  echo 0 >"$STATE/fails"
  [ -n "$PING_URL" ] || exit 0
  free="$("$MEMORY_PRESSURE" -Q 2>/dev/null | sed -n 's/.*free percentage: *\([0-9][0-9]*\)%.*/\1/p' | head -n 1)"
  if [ -n "$free" ]; then
    request "$PING_URL" "data = \"mem_free_pct=$free\"" || { echo "heartbeat: healthy, but the ping failed" >&2; exit 1; }
  else
    request "$PING_URL" || { echo "heartbeat: healthy, but the ping failed" >&2; exit 1; }
  fi
  exit 0
fi

fails=$((fails + 1))
echo "$fails" >"$STATE/fails"
echo "heartbeat: check failed ($what), $fails in a row" >&2
if [ -e "$STATE/offsite" ]; then
  case "$what:$ready" in
    # it finds itself well: a locked database it notices after 5 to 6 minutes and rings itself. Later than that it never will: said here
    hub*'"status":"ready"'*) [ "$fails" -ge "$FAILS_WHILE_READY" ] || exit 1 ;;
    hub*) echo "heartbeat: left to the hub's off-site alarm" >&2; exit 1 ;;
  esac
fi
if [ "$fails" -ge "$FAILS_BEFORE_ALERT" ] && [ -n "$NTFY_URL" ] && [ ! -e "$STATE/alerted" ]; then
  if request "$NTFY_URL" "header = \"Title: agent-infra is down\"" \
    "data = \"The $what on the Mac Mini failed $fails checks in a row.\""; then
    : >"$STATE/alerted"
    # the hub reads this once it is back, to record the alarm and count it against the day's push budget
    echo "$(date +%s) $what" >>"$STATE/alerts"
  else
    echo "heartbeat: the alert could not be sent; trying again next run" >&2
  fi
fi
exit 1
