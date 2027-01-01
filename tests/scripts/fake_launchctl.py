"""A stateful fake launchctl for the installer tests (TASK-071). Loaded jobs are files in <state>/loaded; behaviours are switched
by files in <state>: eio=N (the next N bootstraps fail with EIO), always_fail, already (bootstrap says "already loaded"),
noop (bootstrap exits 0 but loads nothing), never_gone (bootout does not unload), gone_after=N (the job still answers `print`
for N more calls after bootout), not_running (a loaded job says state = waiting),
waiting.LABEL (only that one does)."""

from pathlib import Path

SCRIPT = """#!/bin/sh
S='{state}'; mkdir -p "$S/loaded"
echo "launchctl $*" >> '{log}'
l="${{2##*/}}"
case "$1" in
  print)
    if [ -f "$S/gone_after" ]; then n=$(cat "$S/gone_after"); if [ "$n" -gt 0 ]; then echo $((n-1)) > "$S/gone_after"; echo "state = running"; exit 0; fi; fi
    [ -f "$S/loaded/$l" ] || {{ echo "Could not find service" >&2; exit 113; }}
    if [ -f "$S/not_running" ] || [ -f "$S/waiting.$l" ]; then echo "state = waiting"; else echo "state = running"; echo "pid = 123"; fi ;;
  bootout)
    [ -f "$S/loaded/$l" ] || exit 3
    [ -f "$S/never_gone" ] || rm -f "$S/loaded/$l"; exit 0 ;;
  bootstrap)
    [ -f "$S/always_fail" ] && {{ echo "Bootstrap failed: 5: Input/output error" >&2; exit 5; }}
    [ -f "$S/already" ] && {{ : > "$S/loaded/$(basename "$3" .plist)"; echo "Bootstrap failed: 37: Operation already in progress (service already loaded)" >&2; exit 37; }}
    if [ -f "$S/eio" ]; then n=$(cat "$S/eio"); if [ "$n" -gt 0 ]; then echo $((n-1)) > "$S/eio"; echo "Bootstrap failed: 5: Input/output error" >&2; exit 5; fi; fi
    [ -f "$S/noop" ] || : > "$S/loaded/$(basename "$3" .plist)"
    exit 0 ;;
esac
exit 0
"""


def install(path: Path, state: Path, log: Path) -> None:
    state.mkdir(parents=True, exist_ok=True)
    path.write_text(SCRIPT.format(state=state, log=log))
    path.chmod(0o755)
