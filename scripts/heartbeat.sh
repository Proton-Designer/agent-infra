#!/usr/bin/env bash
# Dead man's switch, local half (TASK-238, Comms v2 1.5). Run every 60 s by launchd (integrations/launchd/install-heartbeat.sh).
#
#   1. a REAL round trip: GET /v1/inbox/peek on the hub with the heartbeat identity's token (authentication + database), 200
#      within 5 s, then brain-mcp's /healthz.
#   2. only when both answer: ping HUB_HEARTBEAT_URL (a Healthchecks.io-style URL). The off-site service raises the alarm when the
#      pings STOP, so a dead hub, a dead Mac and a dead network are all covered.
#   3. after 3 failed checks in a row of the hub, or of the Brain (each is counted for itself): one line to HUB_HEARTBEAT_NTFY, a separate ntfy topic URL, never through the hub. Also after 3 in a row that are neither's own (they fail by turns). Said once
#      per outage. With HUB_DEADMAN=on (docs/runbooks/off-site-alarm.md) a dead hub is left to that alarm, so it rings once, but only
#      while the hub's /readyz said that the alarm is armed; the Brain is still told from here.
#
#      With HUB_HEARTBEAT_AGAIN=on a second and last line follows when it is still down after 120 failed checks (two hours), whoever
#      rang first; between 23:00 and 07:00 it waits for 07:00.
#
#   4. the keeper (scripts/keeper.sh) leaves a sign of life at every run: older than 5 minutes, it is started again from here, and after
#      three such starts Ayman is told. The keeper does the same for this program. Also while nothing else here is switched on.
#   5. a newly taken keeper (run/keeper.unproven) that leaves no sign of life in four runs of this program: the one before it
#      (run/keeper.old) is put back, once, and Ayman is told. Runs are counted, not minutes, so a sleeping Mac counts as nothing.
#
# Off by default: with neither HUB_HEARTBEAT_URL nor HUB_HEARTBEAT_NTFY set it does nothing. Both come from the environment or from
# prod.env (they are read, never sourced). The token is in the Keychain (item agent-hub-heartbeat, account heartbeat). Token and
# URLs reach curl on stdin, so none of them shows in `ps`; nothing here prints them. The alert carries no hub content.
# Exit 0 = healthy or off, 1 = a check or the ping failed, 2 = not set up (no token, and never had one).
# Env overrides (tests): HEARTBEAT_MINUTE, HEARTBEAT_HOUR, HEARTBEAT_TELL_S, CURL, SECURITY, MEMORY_PRESSURE, AGENT_INFRA_DATA, HUB_HEARTBEAT_HUB_URL, HUB_HEARTBEAT_BRAIN_URL.
set -uo pipefail
CURL="${CURL:-curl}"; SECURITY="${SECURITY:-security}"; MEMORY_PRESSURE="${MEMORY_PRESSURE:-memory_pressure}"
DATA="${AGENT_INFRA_DATA:-$HOME/Library/Application Support/agent-infra}"
HUB="${HUB_HEARTBEAT_HUB_URL:-http://127.0.0.1:8700}"
BRAIN="${HUB_HEARTBEAT_BRAIN_URL:-http://127.0.0.1:8710/healthz}"
FAILS_BEFORE_ALERT=3
FAILS_WHILE_READY=10
FAILS_BEFORE_AGAIN=120
STATE="$DATA/heartbeat"

# Every write of this program, also to its log, is made in a shell of its own. With a full disk a write fails, and the bash of macOS
# keeps the words and puts them into the next $(...): the hub's "200" was read as "200x", and a hub that was well counted as down.
say() { ( echo "$*" >&3 2>/dev/null ) 3>&2; }
put() { ( printf '%s\n' "$2" >"$1" ) 2>/dev/null; }  # FILE TEXT

setting() {  # setting NAME: the environment wins, else the last NAME= line of prod.env, quotes stripped
  local v="${!1:-}"
  if [ -z "$v" ] && [ -r "$DATA/prod.env" ]; then
    v="$(sed -n "s/^$1=//p" "$DATA/prod.env" | tail -n 1)"
    v="${v%\"}"; v="${v#\"}"; v="${v%\'}"; v="${v#\'}"
  fi
  printf '%s' "$v"
}

# limit SECONDS command...: the command's output and exit code; killed when it takes longer (macOS has no `timeout`). The Keychain
# did not answer once, and launchd starts no second run while this one waits.
limit() {
  local secs="$1" pid killer rc; shift
  "$@" & pid=$!
  ( exec >/dev/null 2>&1 </dev/null; sleep "$secs"; kill -KILL "$pid" ) & killer=$!
  wait "$pid"; rc=$?
  kill "$killer" 2>/dev/null; wait "$killer" 2>/dev/null
  return "$rc"
}

mkdir -p "$STATE" && chmod 700 "$STATE"
trap ': >"$STATE/beat"' EXIT  # this run came to its end, whatever it found: the keeper looks at the age of this file

# shellcheck source=../integrations/launchd/lib.sh
. "$(dirname "$0")/../integrations/launchd/lib.sh" 2>/dev/null || say "heartbeat: integrations/launchd/lib.sh is not beside scripts/: with a full disk it cannot count"

KEEPER_BEAT="$DATA/run/beats/keeper.json"  # gone when the keeper was taken out on purpose
if [ -e "$KEEPER_BEAT" ] && [ -n "$(find "$KEEPER_BEAT" -mmin +5 2>/dev/null)" ]; then
  tries="$(cat "$STATE/keeper.tries" 2>/dev/null || echo 0)"
  case "$tries" in '' | *[!0-9]*) tries=0 ;; esac
  tries=$((tries + 1)); put "$STATE/keeper.tries" "$tries"
  say "heartbeat: the keeper has not run for 5 minutes: starting it ($tries)"
  # -k: a run that is frozen is ended first, or nothing starts beside it. It is one process (keeper.sh becomes it) and minutes too old
  limit 10 "${LAUNCHCTL:-launchctl}" kickstart -k "gui/$(id -u)/com.agent-infra.keeper" >/dev/null 2>&1 || true
  if [ "$tries" -ge 3 ]; then
    mkdir -p "$DATA/run/say" && put "$DATA/run/say/keeper.txt" "The program that repairs the hub on the Mac Mini has stopped and does not start again."
  fi
else
  rm -f "$STATE/keeper.tries" "$DATA/run/say/keeper.txt"
fi

UNPROVEN="$DATA/run/keeper.unproven"  # written by scripts/keeper.sh adopt
if [ -e "$UNPROVEN" ] && [ -e "$KEEPER_BEAT" ]; then
  mark="$(file_time "$UNPROVEN" %s 2>/dev/null)" && last="$(file_time "$KEEPER_BEAT" %s 2>/dev/null)" || mark="" last=""
  if [ -n "$mark" ] && [ $((last - mark)) -ge 60 ]; then  # a run that began before the adoption ends within a minute of it
    rm -f "$UNPROVEN" "$STATE/keeper.unproven"
  elif [ -n "$mark" ]; then
    seen="$(cat "$STATE/keeper.unproven" 2>/dev/null || echo 0)"
    case "$seen" in '' | *[!0-9]*) seen=0 ;; esac
    seen=$((seen + 1)); put "$STATE/keeper.unproven" "$seen"
    # the mark goes first: whatever fails below, there is no second try
    if [ "$seen" -ge 4 ] && rm -f "$UNPROVEN" && [ -f "$DATA/run/keeper.old/keeper_run.py" ]; then
      rm -f "$STATE/keeper.unproven"
      rm -rf -- "${DATA:?}/run/keeper.bad"
      if mv "$DATA/run/keeper.good" "$DATA/run/keeper.bad" && mv "$DATA/run/keeper.old" "$DATA/run/keeper.good"; then
        say "heartbeat: the new keeper gave no sign of life: the one before runs again"
        mkdir -p "$DATA/run/say" && put "$DATA/run/say/keeper-newcopy.txt" "The new version of the program that repairs the hub on the Mac Mini did not run. The one before it is back."
        limit 10 "${LAUNCHCTL:-launchctl}" kickstart -k "gui/$(id -u)/com.agent-infra.keeper" >/dev/null 2>&1 || true
      fi
    fi
  fi
fi

PING_URL="$(setting HUB_HEARTBEAT_URL)"
NTFY_URL="$(setting HUB_HEARTBEAT_NTFY)"
[ -n "$PING_URL$NTFY_URL" ] || exit 0

TOKEN="${HUB_TOKEN_HEARTBEAT:-}"
[ -n "$TOKEN" ] || TOKEN="$(limit "${HEARTBEAT_KEYCHAIN_S:-10}" "$SECURITY" find-generic-password -a heartbeat -s agent-hub-heartbeat -w 2>/dev/null || true)"
# No token on a Mac where this has worked before (`count` is there): the Keychain is locked or does not answer. The alarm must not
# fall silent for that: it goes on with the address that needs no token, and after three such runs the Keychain itself is told.
if [ -z "$TOKEN" ] && [ -e "$STATE/count" ]; then
  tries="$(cat "$STATE/keychain.tries" 2>/dev/null || echo 0)"
  case "$tries" in '' | *[!0-9]*) tries=0 ;; esac
  tries=$((tries + 1)); put "$STATE/keychain.tries" "$tries"
  say "heartbeat: the Keychain gives no token ($tries in a row): checking without it"
  if [ "$tries" -ge 3 ]; then
    mkdir -p "$DATA/run/say" && put "$DATA/run/say/keychain.txt" "The Keychain on the Mac Mini does not answer. This alarm goes on without it, but programs that start now may not get their sign-in. It usually helps to unlock the Mini's screen."
  fi
elif [ -n "$TOKEN" ]; then
  rm -f "$STATE/keychain.tries" "$DATA/run/say/keychain.txt"
fi
if [ -z "$TOKEN" ] && [ ! -e "$STATE/count" ]; then
  say "heartbeat: not set up: no Keychain item agent-hub-heartbeat. Run integrations/launchd/install-heartbeat.sh"
  exit 2
fi
case "$TOKEN$PING_URL$NTFY_URL" in  # they are written into a curl config on stdin: nothing that could end a quoted value
  *'"'* | *'\'* | *$'\n'*) say "heartbeat: a token or URL holds a quote, backslash or newline: refusing"; exit 2 ;;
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

# What must be remembered from one run to the next is also kept in the TIME of two files (tried on a full disk: nothing can be
# written there, not even an empty file, but the time of a file that is there can be set). `count`: the minutes since
# the start of 1 Jan 2000 are the number of failed checks in a row, 1439 at most. `rang`, `again`: the year 2001 = this outage has
# been told, and told a second time.
year_of() { file_time "$1" %Y 2>/dev/null; }
set_time() { { [ -e "$1" ] || : >"$1"; } 2>/dev/null; touch -c -t "$2" "$1" 2>/dev/null; }
# `fails` and `count` are the checks in a row that failed at all; `.hub` and `.brain` of them, those of the one alone.
keep_count() {  # keep_count "" | .hub | .brain  N
  put "$STATE/fails$1" "$2"
  local n=$(($2 > 1439 ? 1439 : $2))
  set_time "$STATE/count$1" "20000101$(printf %02d%02d $((n / 60)) $((n % 60)))"
}
count_of() {  # count_of "" | .hub | .brain
  local had n
  had="$(cat "$STATE/fails$1" 2>/dev/null || echo 0)"
  case "$had" in '' | *[!0-9]*) had=0 ;; esac
  if [ "$(year_of "$STATE/count$1")" = 2000 ]; then
    n=$((10#$(file_time "$STATE/count$1" %H) * 60 + 10#$(file_time "$STATE/count$1" %M)))
    [ "$n" = 1439 ] && [ "$had" -gt 1439 ] || had="$n"
  fi
  printf '%s' "$had"
}
own_count() {  # own_count .hub | .brain: with no count of its own (the first run after this came, or a full disk since), all
  if [ -e "$STATE/count$1" ]; then count_of "$1"; else printf '%s' "$fails"; fi
}
fails="$(count_of "")"
hub_fails="$(own_count .hub)"
brain_fails="$(own_count .brain)"

# SAY: a sentence left in run/say/<name>.txt (ops/dbguard.py, ops/backup.py, the keeper) is passed on once; a new text again. Straight
# to the phone, whatever the hub does. Only the keeper's words about another service than the hub (keeper-<service>) and `settings` (ops run on its last good settings) are handed to the
# hub while it is ready (heartbeat/tell/<time>.<name>): it raises them under the quiet hours and the day's budget and takes the file
# away (hub/messages/attention.py). A file still there after 15 minutes goes straight to the phone after all.
TELL_S="${HEARTBEAT_TELL_S:-900}"
for_the_hub() {
  case "$1" in keeper-hub | keeper-python) return 1 ;; keeper-* | settings | keychain) ;; *) return 1 ;; esac
  printf 'url = "%s"\n' "$HUB/readyz" | "$CURL" -q -s --max-time 5 --noproxy '127.0.0.1' -K - 2>/dev/null | grep -q '"status":"ready"'
}
# The hub reads `alerts` once it is back, to record what rang and count it against the day's push budget.
note_alert() { ( printf '%s\n' "$1" >>"$STATE/alerts" ) 2>/dev/null; }
hand_over() {  # NAME TEXT: whole or not at all
  local to="$STATE/tell/$(date +%s).$1"
  mkdir -p "$STATE/tell" && put "$STATE/tell.new" "$2" && mv "$STATE/tell.new" "$to"
}
# That a sentence was sent is written down BEFORE it goes out, and read back: with a full disk it cannot be, and it would go out again
# at every run. Then only in the first minute of an hour. (Trying the disk with another file is no help: one write goes through and
# the next does not.)
noted() {  # FILE RECORD
  cp "$1" "$2" 2>/dev/null; cmp -s "$1" "$2" && return 0
  rm -f "$2" 2>/dev/null
  [ "${HEARTBEAT_MINUTE:-$(date +%M)}" = 00 ]
}
if [ -n "$NTFY_URL" ]; then
  for f in "$STATE"/said-*; do  # taken back: the same fault later is a new one
    [ ! -e "$f" ] || [ -e "$DATA/run/say/${f##*/said-}.txt" ] || rm -f "$f" "$STATE"/tell/*."${f##*/said-}"  # and not told late
  done
  for f in "$DATA"/run/say/*.txt; do
    [ -s "$f" ] || continue
    said="$STATE/said-$(basename "$f" .txt)"
    cmp -s "$f" "$said" && continue
    noted "$f" "$said" || continue
    text="$(head -c 400 "$f" | tr -d '"\\\r' | tr '\n' ' ')"
    if for_the_hub "$(basename "$f" .txt)" && hand_over "$(basename "$f" .txt)" "$text"; then
      :
    elif request "$NTFY_URL" "header = \"Title: Agent Hub needs a look\"" "data = \"$text\""; then
      note_alert "$(date +%s) say:$(basename "$f" .txt) $text"
    else rm -f "$said"; say "heartbeat: $(basename "$f" .txt): could not be sent; trying again next run"; fi
  done
  for f in "$STATE"/tell/*; do  # handed over, and the hub has not taken it
    [ -s "$f" ] || continue
    at="$(basename "$f")"; name="${at#*.}"; at="${at%%.*}"
    case "$at" in '' | *[!0-9]*) continue ;; esac
    [ $(($(date +%s) - at)) -ge "$TELL_S" ] || continue
    text="$(head -c 400 "$f" | tr -d '"\\\r' | tr '\n' ' ')"
    # the same time and name as in the file: a hub that did raise it in this moment does not raise it a second time
    if request "$NTFY_URL" "header = \"Title: Agent Hub needs a look\"" "data = \"$text\""; then
      rm -f "$f"  # first: with a full disk the next line fails, and the phone must not ring every minute
      note_alert "$at say:$name $text"
    else say "heartbeat: $name: could not be sent; trying again next run"; fi
  done
fi

what=""
if [ -n "$TOKEN" ]; then request "$HUB/v1/inbox/peek" "header = \"Authorization: Bearer $TOKEN\"" || what="hub"
else request "$HUB/readyz" || what="hub"; fi
if [ -n "$what" ]; then hub_fails=$((hub_fails + 1)); else hub_fails=0; fi
if request "$BRAIN"; then brain_fails=0; else what="${what:+$what and }brain"; brain_fails=$((brain_fails + 1)); fi
keep_count .hub "$hub_fails"
keep_count .brain "$brain_fails"
# `turns`: failed checks in a row in which neither had three of its own. By turns, no count of one alone ever gets there.
if [ -z "$what" ] || [ "$hub_fails" -ge "$FAILS_BEFORE_ALERT" ] || [ "$brain_fails" -ge "$FAILS_BEFORE_ALERT" ]; then turns=0
else turns=$(($(count_of .turns) + 1)); fi
keep_count .turns "$turns"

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
  set_time "$STATE/rang" 200001010000
  set_time "$STATE/again" 200001010000
  keep_count "" 0
  [ -n "$PING_URL" ] || exit 0
  free="$("$MEMORY_PRESSURE" -Q 2>/dev/null | sed -n 's/.*free percentage: *\([0-9][0-9]*\)%.*/\1/p' | head -n 1)"
  if [ -n "$free" ]; then
    request "$PING_URL" "data = \"mem_free_pct=$free\"" || { say "heartbeat: healthy, but the ping failed"; exit 1; }
  else
    request "$PING_URL" || { say "heartbeat: healthy, but the ping failed"; exit 1; }
  fi
  exit 0
fi

fails=$((fails + 1))
keep_count "" "$fails"
say "heartbeat: check failed ($what), $fails in a row"
if [ "$fails" -ge "$FAILS_BEFORE_AGAIN" ] && [ -n "$NTFY_URL" ] && [ "$(year_of "$STATE/again")" != 2001 ] && [ "$(setting HUB_HEARTBEAT_AGAIN)" = on ]; then
  hour=$((10#${HEARTBEAT_HOUR:-$(date +%H)}))
  if [ "$hour" -ge 7 ] && [ "$hour" -lt 23 ]; then
    still="The $what on the Mac Mini has not answered for $((fails / 60)) hours."
    [ "$turns" -lt "$FAILS_BEFORE_ALERT" ] || still="The hub and the Brain on the Mac Mini have failed by turns for $((fails / 60)) hours."
    if request "$NTFY_URL" "header = \"Title: agent-infra is still down\"" "data = \"$still This is the last message about it.\""; then
      set_time "$STATE/again" 200101010000
      set_time "$STATE/rang" 200101010000  # when the first could never be sent, this one is enough
      note_alert "$(date +%s) $what"
    else
      say "heartbeat: the second alert could not be sent; trying again next run"
    fi
  fi
fi
if [ -e "$STATE/offsite" ]; then
  case "$what:$ready" in
    # it finds itself well: a locked database it notices after 5 to 6 minutes and rings itself. Later than that it never will: said here
    hub*'"status":"ready"'*) [ "$hub_fails" -ge "$FAILS_WHILE_READY" ] || exit 1 ;;
    hub*) say "heartbeat: left to the hub's off-site alarm"; exit 1 ;;
  esac
fi
# named: who has failed often enough for itself. Two failures of the hub and one of the Brain are not three of either: by turns.
down="" times=0
if [ "$hub_fails" -ge "$FAILS_BEFORE_ALERT" ]; then down="hub" times="$hub_fails"; fi
if [ "$brain_fails" -ge "$FAILS_BEFORE_ALERT" ]; then
  [ -n "$down" ] && [ "$times" -le "$brain_fails" ] || times="$brain_fails"
  down="${down:+$down and }brain"
fi
line="The $down on the Mac Mini failed $times checks in a row."
if [ -z "$down" ] && [ "$turns" -ge "$FAILS_BEFORE_ALERT" ]; then
  down="hub and brain" line="The hub and the Brain on the Mac Mini failed by turns, $turns checks in a row."
fi
if [ -n "$down" ] && [ -n "$NTFY_URL" ] && [ ! -e "$STATE/alerted" ] && [ "$(year_of "$STATE/rang")" != 2001 ]; then
  if request "$NTFY_URL" "header = \"Title: agent-infra is down\"" \
    "data = \"$line\""; then
    { : >"$STATE/alerted"; } 2>/dev/null
    set_time "$STATE/rang" 200101010000
    note_alert "$(date +%s) $down"
  else
    say "heartbeat: the alert could not be sent; trying again next run"
  fi
fi
exit 1
