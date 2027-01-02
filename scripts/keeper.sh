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
# It runs from <data>/run/keeper.good, the last version that passed its own check: a bad release never gets to repair anything. One
# that passes the check and then leaves no sign of life is replaced by the one before (keeper.old), once, by scripts/heartbeat.sh.
# This file only looks for a Python that works, so that the keeper outlives a broken environment; with none it says so (run/say).
# Env overrides (tests): AGENT_INFRA_DATA, KEEPER_PYTHONS (one path a line).
set -uo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
DATA="${AGENT_INFRA_DATA:-$HOME/Library/Application Support/agent-infra}"
RUN="$DATA/run"
GOOD="$RUN/keeper.good"
FILES="keeper.py keeper_table.py keeper_look.py keeper_hands.py keeper_boot.py keeper_run.py hold.py offnote.py supervise.py incidents.py door.py venv_repair.py"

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
  # scripts/heartbeat.sh needs no Python and sends it, once
  mkdir -p "$RUN/say" && echo "The program that repairs the hub on the Mac Mini cannot run: no Python works there." >"$RUN/say/keeper-python.txt"
  exit 1
fi
rm -f -- "${RUN:?}/say/keeper-python.txt"

keeper() { "$python" -I -S -B "$@"; }
# A run that began before the adoption may still write its sign of life just after it: only one a minute later counts.
proven() {
  local mark beat
  # shellcheck source=../integrations/launchd/lib.sh
  . "$REPO/integrations/launchd/lib.sh" 2>/dev/null  # here only: a run of the keeper must not need it
  mark="$(file_time "$RUN/keeper.unproven" %s 2>/dev/null)" && beat="$(file_time "$RUN/beats/keeper.json" %s 2>/dev/null)" && [ $((beat - mark)) -ge 60 ]
}
case "${1:-}" in
  check) keeper "$REPO/ops/keeper_run.py" check ;;
  adopt)
    keeper "$REPO/ops/keeper_run.py" check || { echo "keeper: this version cannot work: the one before stays" >&2; exit 1; }
    umask 077
    mkdir -p "$RUN" && rm -rf -- "${RUN:?}/keeper.new" && mkdir "$RUN/keeper.new" || exit 1
    for f in $FILES; do cp "$REPO/ops/$f" "$RUN/keeper.new/$f" || exit 1; done
    keeper "$RUN/keeper.new/keeper_run.py" check >/dev/null || { echo "keeper: the copy does not work: the one before stays" >&2; exit 1; }
    # The one running has not shown yet that it works (the mark is still there and no run of it left its sign of life a minute
    # later): it does not take the place of the one before, which is the last that is known to have worked.
    if [ -e "$RUN/keeper.unproven" ] && [ -d "$RUN/keeper.old" ] && ! proven; then rm -rf -- "${GOOD:?}"
    else rm -rf -- "${RUN:?}/keeper.old"; fi
    [ ! -d "$GOOD" ] || mv "$GOOD" "$RUN/keeper.old"  # a run in this moment takes the checkout's
    mv "$RUN/keeper.new" "$GOOD" || exit 1
    rm -f -- "$DATA/heartbeat/keeper.unproven" "$RUN/say/keeper-newcopy.txt"
    [ ! -d "$RUN/keeper.old" ] || : >"$RUN/keeper.unproven"  # from here on scripts/heartbeat.sh waits for its sign of life
    echo "keeper: this version runs from now on"
    ;;
  *)
    from="$GOOD"
    [ -f "$from/keeper_run.py" ] || from="$REPO/ops"
    exec "$python" -I -S -B "$from/keeper_run.py" "$@"  # the job IS the program: whoever ends the job ends it, and its lock goes
    ;;
esac
