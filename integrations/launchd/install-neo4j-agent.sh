#!/usr/bin/env bash
# Run Neo4j under our own KeepAlive LaunchAgent instead of `brew services` (TASK-052).
#   integrations/launchd/install-neo4j-agent.sh               stop brew's service, install + start ours, wait for bolt
#   integrations/launchd/install-neo4j-agent.sh --uninstall   remove ours, hand Neo4j back to `brew services`
# Idempotent: when ours is already installed (same plist), loaded, and bolt answers, it changes nothing.
# Same binary/conf/store as brew (the data dir is /opt/homebrew/var/neo4j either way): no data is moved.
# "Stopped" means bolt is quiet AND no Neo4j JVM is left (the JVM keeps the store lock and pid after bolt closes; starting the
# next one early is the 2026-11-22 outage). After every start, Neo4j must listen on 127.0.0.1 only (exit 1 otherwise).
# Env overrides (tests): BREW, LAUNCHCTL, NC, PGREP, LSOF, AGENTS_DIR, NEO4J_BIN, NEO4J_VAR, BOLT_PORT, WAIT_S, POLL_S.
set -euo pipefail
LABEL=com.agent-infra.neo4j
BREW_LABELS=(sh.brew.neo4j homebrew.mxcl.neo4j)
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
BREW="${BREW:-brew}"; LAUNCHCTL="${LAUNCHCTL:-launchctl}"; NC="${NC:-nc}"; PGREP="${PGREP:-pgrep}"; LSOF="${LSOF:-lsof}"
AGENTS_DIR="${AGENTS_DIR:-$HOME/Library/LaunchAgents}"
BOLT_PORT="${BOLT_PORT:-7687}"; WAIT_S="${WAIT_S:-120}"; POLL_S="${POLL_S:-2}"
UID_="$(id -u)"; DEST="$AGENTS_DIR/$LABEL.plist"
bolt_up() { "$NC" -z 127.0.0.1 "$BOLT_PORT" >/dev/null 2>&1; }
jvm_up() { "$PGREP" -f 'org\.neo4j\.server' >/dev/null 2>&1; }
wait_for() {  # wait_for up|down  (integer WAIT_S, fractional POLL_S allowed); down = bolt quiet AND the JVM gone
  local end=$((SECONDS + WAIT_S))
  while true; do
    if [ "$1" = up ]; then bolt_up && return 0; else { bolt_up || jvm_up; } || return 0; fi
    [ "$SECONDS" -lt "$end" ] || return 1
    sleep "$POLL_S"
  done
}
loaded() { "$LAUNCHCTL" print "gui/$UID_/$1" >/dev/null 2>&1; }
# Bind guard: every Neo4j listener (bolt 7687, http 7474, https 7473) must be on 127.0.0.1 / [::1]. The pin lives in the
# versioned Cellar neo4j.conf, so a `brew upgrade` can bring back the stock 0.0.0.0 silently.
bind_check() {
  local bad
  bad="$("$LSOF" -nP -iTCP:7687 -iTCP:7474 -iTCP:7473 -sTCP:LISTEN 2>/dev/null | awk '/\(LISTEN\)/ { a=$(NF-1); h=a; sub(/:[0-9]+$/, "", h); if (h != "127.0.0.1" && h != "[::1]") print a }')"
  [ -z "$bad" ] && return 0
  echo "install-neo4j-agent: Neo4j listens beyond 127.0.0.1 ($(echo $bad | tr '\n' ' ')): set server.default_listen_address=127.0.0.1 in \$(brew --prefix neo4j)/libexec/conf/neo4j.conf, then: launchctl kickstart -k gui/$UID_/$LABEL" >&2
  return 1
}
esc() {  # plist text (XML-escape & < >) as sed replacement text (escape the delimiter |, & and backslash)
  printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g' | sed -e 's/[\\&|]/\\&/g'
}

if [ "${1:-}" = "--uninstall" ]; then
  "$LAUNCHCTL" bootout "gui/$UID_/$LABEL" 2>/dev/null || true
  rm -f "$DEST"
  wait_for down || { echo "install-neo4j-agent: Neo4j still answers on $BOLT_PORT after bootout" >&2; exit 1; }
  "$BREW" services start neo4j || true
  if ! wait_for up; then  # brew has no KeepAlive: one retry, then say so loudly (Neo4j is DOWN)
    "$BREW" services start neo4j || true
    wait_for up || { echo "install-neo4j-agent: brew's Neo4j did not come up within ${WAIT_S}s: Neo4j is DOWN, run: brew services start neo4j" >&2; exit 1; }
  fi
  bind_check || exit 1
  echo "removed $LABEL; Neo4j is back under brew services (no KeepAlive: dod-check will say so)"; exit 0
fi

BIN="${NEO4J_BIN:-$("$BREW" --prefix neo4j 2>/dev/null || true)/bin/neo4j}"
VAR="${NEO4J_VAR:-$("$BREW" --prefix 2>/dev/null || true)/var/neo4j}"
[ -x "$BIN" ] || { echo "install-neo4j-agent: neo4j binary not found at $BIN (brew install neo4j)" >&2; exit 1; }
[ -d "$VAR" ] || { echo "install-neo4j-agent: data dir $VAR not found (has brew's Neo4j ever run?)" >&2; exit 1; }
mkdir -p "$AGENTS_DIR" "$HOME/Library/Logs/agent-infra"
NEW="$(mktemp "${TMPDIR:-/tmp}/neo4j-agent.XXXXXX")"; trap 'rm -f "$NEW"' EXIT
sed -e "s|__NEO4J_BIN__|$(esc "$BIN")|g" -e "s|__NEO4J_VAR__|$(esc "$VAR")|g" -e "s|__HOME__|$(esc "$HOME")|g" "$REPO/integrations/launchd/$LABEL.plist" > "$NEW"
plutil -lint "$NEW" >/dev/null 2>&1 || [ "${SKIP_LINT:-0}" = 1 ] || { echo "install-neo4j-agent: rendered plist is invalid" >&2; exit 1; }
brew_left=0; for l in "${BREW_LABELS[@]}"; do { loaded "$l" || [ -f "$AGENTS_DIR/$l.plist" ]; } && brew_left=1; done
if [ "$brew_left" = 0 ] && loaded "$LABEL" && [ -f "$DEST" ] && cmp -s "$NEW" "$DEST" && bolt_up; then
  bind_check || exit 1
  echo "$LABEL already installed and Neo4j answers on $BOLT_PORT: nothing to do"; exit 0
fi

echo ">> stopping brew's Neo4j service (two Neo4js must never run)"
"$BREW" services stop neo4j >/dev/null 2>&1 || true
for l in "${BREW_LABELS[@]}"; do
  "$LAUNCHCTL" bootout "gui/$UID_/$l" 2>/dev/null || true
  rm -f "$AGENTS_DIR/$l.plist"
done
wait_for down || { echo "install-neo4j-agent: Neo4j still answers on $BOLT_PORT after stopping brew's service: stop it by hand, then rerun" >&2; exit 1; }
echo ">> installing $LABEL"
install -m 644 "$NEW" "$DEST"
if loaded "$LABEL"; then  # re-install over a running agent: its JVM must be gone before the next start
  "$LAUNCHCTL" bootout "gui/$UID_/$LABEL" 2>/dev/null || true
  wait_for down || { echo "install-neo4j-agent: the old Neo4j did not exit within ${WAIT_S}s: stop it by hand, then rerun" >&2; exit 1; }
fi
boot_ok=0
for attempt in 1 2 3; do  # bootstrap right after a bootout can fail with "5: Input/output error" while the job is torn down
  if "$LAUNCHCTL" bootstrap "gui/$UID_" "$DEST"; then boot_ok=1; break; fi
  sleep "$POLL_S"
done
[ "$boot_ok" = 1 ] || { echo "install-neo4j-agent: launchctl bootstrap failed 3 times" >&2; exit 1; }
if ! wait_for up; then
  echo "install-neo4j-agent: bolt did not answer within ${WAIT_S}s: see ~/Library/Logs/agent-infra/neo4j.log. Roll back with --uninstall." >&2; exit 1
fi
bind_check || exit 1
echo "installed $LABEL (KeepAlive); Neo4j answers on $BOLT_PORT. Restart it with: launchctl kickstart -k gui/$UID_/$LABEL"
