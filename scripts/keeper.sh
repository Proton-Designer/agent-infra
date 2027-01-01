#!/bin/bash
# The keeper (ops/keeper_run.py), once a minute by launchd (integrations/launchd/install-keeper.sh): looks at the hub, the Brain, its
# database and the local AI model, and repairs what is frozen or was switched off and forgotten, one step a run, within limits.
#
#   scripts/keeper.sh                     one run
#   scripts/keeper.sh report              what it may repair, how each service is, what it did last
#   scripts/keeper.sh pause 2h "why"      no repairs for that long; ends by itself     scripts/keeper.sh resume
#   scripts/keeper.sh check               can the keeper of THIS checkout work? Writes nothing
#   scripts/keeper.sh adopt               check, then make it the one that runs (every deploy does this)
#
# It runs from <data>/run/keeper.good, the last version that passed its own check: a bad release never gets to repair anything.
# This file only looks for a Python that works, so that the keeper outlives a broken environment; with none it says so once.
# Env overrides (tests): AGENT_INFRA_DATA, KEEPER_PYTHONS (one path a line), CURL.
set -uo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
DATA="${AGENT_INFRA_DATA:-$HOME/Library/Application Support/agent-infra}"
RUN="$DATA/run"
GOOD="$RUN/keeper.good"
FILES="keeper.py keeper_table.py keeper_look.py keeper_hands.py keeper_run.py hold.py offnote.py supervise.py"

candidates() {
  if [ -n "${KEEPER_PYTHONS:-}" ]; then printf '%s\n' "$KEEPER_PYTHONS"; return; fi
  echo "$REPO/.venv/bin/python"
  ls -d "$HOME"/.local/share/uv/python/cpython-3.*/bin/python3 2>/dev/null
  # without Apple's command line tools /usr/bin/python3 only opens a window that offers to install them
  ! /usr/bin/xcode-select -p >/dev/null 2>&1 || echo /usr/bin/python3
}

python=""
while IFS= read -r p; do
  [ -x "$p" ] && "$p" -I -S -c 'import fcntl, http.client, json, subprocess' >/dev/null 2>&1 && python="$p" && break
done < <(candidates)

if [ -z "$python" ]; then
  echo "keeper: no Python works: nothing is looked after" >&2
  url="${HUB_HEARTBEAT_NTFY:-}"
  [ -n "$url" ] || url="$(sed -n 's/^HUB_HEARTBEAT_NTFY=//p' "$DATA/prod.env" 2>/dev/null | tail -n 1 | tr -d "\"'")"
  case "$url" in '' | *'"'* | *'\'*) exit 1 ;; esac
  [ ! -e "$RUN/keeper.nopython" ] || exit 1
  # the address goes to curl on stdin, so it does not show in `ps`
  printf 'url = "%s"\nheader = "Title: Agent Hub needs a look"\ndata = "The program that repairs the hub on the Mac Mini cannot run: no Python works there."\n' "$url" |
    "${CURL:-curl}" -q -s -f -o /dev/null --max-time 10 -K - && mkdir -p "$RUN" && : >"$RUN/keeper.nopython"
  exit 1
fi
rm -f -- "${RUN:?}/keeper.nopython"

keeper() { "$python" -I -S -B "$@"; }
case "${1:-}" in
  check) keeper "$REPO/ops/keeper_run.py" check ;;
  adopt)
    keeper "$REPO/ops/keeper_run.py" check || { echo "keeper: this version cannot work: the one before stays" >&2; exit 1; }
    umask 077
    mkdir -p "$RUN" && rm -rf -- "${RUN:?}/keeper.new" && mkdir "$RUN/keeper.new" || exit 1
    for f in $FILES; do cp "$REPO/ops/$f" "$RUN/keeper.new/$f" || exit 1; done
    keeper "$RUN/keeper.new/keeper_run.py" check >/dev/null || { echo "keeper: the copy does not work: the one before stays" >&2; exit 1; }
    rm -rf -- "${RUN:?}/keeper.old"
    [ ! -d "$GOOD" ] || mv "$GOOD" "$RUN/keeper.old"  # a run in this moment takes the checkout's
    mv "$RUN/keeper.new" "$GOOD" && echo "keeper: this version runs from now on"
    ;;
  *)
    from="$GOOD"
    [ -f "$from/keeper_run.py" ] || from="$REPO/ops"
    keeper "$from/keeper_run.py" "$@"
    ;;
esac
