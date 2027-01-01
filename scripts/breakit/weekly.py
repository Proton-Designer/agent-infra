"""THE WEEKLY DRILL (phase 12): every row of the break-it drill on the copy, one after another, at night.

  python -m scripts.breakit.weekly                 what the nightly launchd job runs; does nothing unless switched on
  python -m scripts.breakit.weekly --any-time      the same by day, to watch a run
  python -m scripts.breakit.weekly one ROW DIR     one row, started by the line above inside the drill lane
  python -m scripts.breakit.weekly check           the self-test's line: 0 = the last round is clean and rounds go on
  python -m scripts.breakit.weekly show            where the round stands

Switched on by the file <data>/run/drill-week.on. A round is every row once; the next starts seven days after the one before
began. No row starts outside the night (00:00 to 05:30), or while the Mini is tight: short of memory, under 20 GB of disk, a
release or a full check at work. A row under way is stopped when the Mini gets tight, and the next night begins with it. A row
that did not end as it should (a planted one should be red) is a line in run/incidents.jsonl. The table is
<data>/run/drill-week/<date>/table.md. Only the copy is touched: this file starts the drill, nothing else."""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from hub_teams import jobs
from ops import hold, incidents
from scripts.breakit import copy

REPO = Path(__file__).resolve().parents[2]
EVERY_S = 7 * 86400
SLACK_S = 6 * 3600  # a round begun at 00:40 may be followed by one begun at 00:30 a week later
NIGHT = ((0, 0), (5, 30))  # no row starts outside it; one under way may end after it
MIN_FREE_GB = float(os.environ.get("DRILL_WEEK_MIN_FREE_GB") or 20)
LOOK_S = 20.0  # how often a row under way looks whether the Mini got tight
ROW_LIMIT_S = 3600.0
END_S = 300.0  # the copy's time to take itself down
TRIES = 2  # a row that could not be run
STOPS = 3  # a row that was stopped this often is left out of the round
NOTHING = 3  # runs in a row with no result: the drill itself does not run, so the night ends
# a full check, by its description or its command. A release itself is the deploy lane and its lock, not a word in a description
BIG = re.compile(r"full check|make check\b", re.IGNORECASE)
STOPPED, NOT_NOW = 74, 75  # `one`: stopped while running; not started
RUN_DIR = re.compile(r"run-\d{6}")


def data_dir() -> Path:
    return Path(
        os.environ.get("AGENT_INFRA_DATA") or "~/Library/Application Support/agent-infra"
    ).expanduser()


def switch(data: Path) -> Path:
    return data / "run" / "drill-week.on"


def _state_file(data: Path) -> Path:
    return data / "run" / "drill-week" / "state.json"


def load(data: Path) -> dict:
    try:
        got = json.loads(_state_file(data).read_text())
    except (OSError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


def save(data: Path, state: dict) -> None:
    path = _state_file(data)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_suffix(".new")
    tmp.write_text(json.dumps(state, indent=1))
    os.replace(tmp, path)


def expected(row: str) -> str:
    return "red" if row.startswith("planted") else "green"


def all_rows() -> list[str]:
    from scripts.breakit import __main__ as drill  # it registers every row

    return list(drill.rows.ROWS)


# ----------------------------------------------------------------------------------------------------------- when not


def tight(data: Path) -> str:
    """Why no drill should be at work on this Mini now; "" when it may."""
    if jobs.memory_pressure() >= 2:
        return "the Mini is short of memory"
    free = shutil.disk_usage(Path.home()).free / 1e9
    if free < MIN_FREE_GB:
        return f"under {MIN_FREE_GB:.0f} GB of disk free ({free:.1f})"
    if hold.deploying(str(data)):
        return "a release is being put on"
    if any(jobs.holder(slot) for slot in jobs.slot_names("deploy")):
        return "a release is being put on"
    for slot in jobs.slot_names("heavy"):
        got = jobs.holder(slot)
        if BIG.search(f"{got.get('what', '')} {got.get('cmd', '')}"):
            return f"a full check is running ({got.get('who', '?')})"
    return ""


def at_night(now: float) -> bool:
    t = time.localtime(now)
    return NIGHT[0] <= (t.tm_hour, t.tm_min) < NIGHT[1]


def not_now(data: Path, any_time: bool) -> str:
    if not any_time and not at_night(time.time()):
        return "outside the night"
    return tight(data)


# ------------------------------------------------------------------------------------------------------------ one row


def _record(out: Path, row: str, after: int) -> dict:
    """The row's line written after the first `after` lines of rows.jsonl; {} when there is none."""
    try:
        lines = (out / "rows.jsonl").read_text().splitlines()[after:]
        for line in reversed(lines):
            got = json.loads(line)
            if got.get("key") == row:
                return got
    except (OSError, ValueError):
        pass
    return {}


def _lines(out: Path) -> int:
    try:
        return len((out / "rows.jsonl").read_text().splitlines())
    except OSError:
        return 0


def clear(record: dict, row: str, before: set[Path], base: Path) -> Path | None:
    """The folder this run of a row made goes when the row ended as it should: a round must not fill the disk. Only a folder that
    was not there before this run, directly under the drill's own base; a row that went wrong keeps its folder."""
    name = str(record.get("run", "")).split(" ")[-1]
    folder = base / name
    if record.get("colour") != expected(row) or not RUN_DIR.fullmatch(name):
        return None
    if folder in before or folder.is_symlink() or not folder.is_dir():
        return None
    shutil.rmtree(folder, ignore_errors=True)
    return folder


def _drill(*args: str) -> list[str]:
    return [sys.executable, "-m", "scripts.breakit", *args]


def _heed_sigint() -> None:
    """Whoever started us may ignore SIGINT, and the drill would then never hear that it is to take its copy down."""
    signal.signal(signal.SIGINT, signal.SIG_DFL)


def one(row: str, out: Path, data: Path, any_time: bool, argv: list[str] | None = None) -> int:
    """Run inside the drill lane's slot: looks again, since the wait for the slot may have been long."""
    if why := not_now(data, any_time):
        print(f"weekly drill: {row} not started: {why}", flush=True)
        return NOT_NOW
    before, had = set(copy.BASE.glob("run-*")), _lines(out)
    proc = subprocess.Popen(
        argv or _drill(row, "--out", str(out)), cwd=REPO, preexec_fn=_heed_sigint
    )
    end = time.monotonic() + ROW_LIMIT_S
    why = ""
    while not why:
        try:
            proc.wait(timeout=LOOK_S)
            break
        except subprocess.TimeoutExpired:
            why = tight(data) or ("the row took over an hour" if time.monotonic() > end else "")
    if why:
        print(f"weekly drill: {row} stopped: {why}", flush=True)
        proc.send_signal(signal.SIGINT)  # the drill's own `finally` takes the copy down
        try:
            proc.wait(timeout=END_S)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            if argv is None:  # it could not take its copy down itself
                subprocess.run(_drill("down"), cwd=REPO, timeout=END_S, check=False)
        return STOPPED
    clear(_record(out, row, had), row, before, copy.BASE)
    return 0


# ----------------------------------------------------------------------------------------------------------- a round


def start(data: Path, state: dict, now: float, rows: list[str]) -> dict:
    """The round to go on with: the one under way, or a new one when the last began a week ago; {} when none is due."""
    if state.get("left"):
        return state
    if state and now - state["started"] < EVERY_S - SLACK_S:
        return {}
    folder = data / "run" / "drill-week" / time.strftime("%Y-%m-%d", time.localtime(now))
    return {
        "started": now,
        "dir": str(folder),
        "left": rows,
        "done": {},
        "tries": {},
        "stops": {},
        "last": now,
        "finished": None,
        "held": "",
    }


def _in_lane(row: str, out: Path, any_time: bool) -> int:
    inner = [sys.executable, "-m", "scripts.breakit.weekly", "one", row, str(out)]
    outer = [sys.executable, "-m", "hub_teams.jobs", "drill", "--what", f"weekly drill: {row}"]
    argv = [*outer, "--", *inner, *(["--any-time"] if any_time else [])]
    return subprocess.run(argv, cwd=REPO, check=False).returncode


def _note(data: Path, row: str, what: str) -> None:
    try:
        incidents.add(str(data / "run"), f"drill:{row}", what, "nothing", False, "drill")
    except OSError as e:
        print(f"weekly drill: could not note {row}: {type(e).__name__}", flush=True)


def _leave(state: dict, row: str, colour: str) -> None:
    state["left"].remove(row)
    state["done"][row] = colour
    state["last"] = time.time()


def go(data: Path, any_time: bool = False, in_lane=_in_lane, rows=all_rows) -> int:
    if not switch(data).exists():
        print("weekly drill: off", flush=True)
        return 0
    state = load(data)
    if not state.get("left"):
        state = start(data, state, time.time(), rows())
        if not state:
            print("weekly drill: this week's round is done", flush=True)
            return 0
        save(data, state)
    out = Path(state["dir"])
    known = set(rows())
    for gone in [r for r in state["left"] if r not in known]:  # a release took a row away
        state["left"].remove(gone)
    why, nothing = "", 0
    while state["left"] and not why and switch(data).exists():
        row = state["left"][0]
        if why := not_now(data, any_time):
            break
        had = _lines(out)
        code = in_lane(row, out, any_time)
        if code == NOT_NOW:
            why = not_now(data, any_time) or "the Mini was tight when the row's turn came"
        elif code == STOPPED:
            why = "a row was stopped"
            state["stops"][row] = state["stops"].get(row, 0) + 1
            if state["stops"][row] >= STOPS:
                _note(data, row, "a weekly drill row was stopped three times and left out")
                _leave(state, row, "empty")
        elif (colour := _record(out, row, had).get("colour")) in ("green", "red"):
            if colour != expected(row):
                _note(data, row, "a weekly drill row did not end as it should")
            _leave(state, row, colour)
            nothing = 0
        else:
            nothing += 1
            if nothing >= NOTHING:
                why = "three runs in a row gave no result"
            state["tries"][row] = state["tries"].get(row, 0) + 1
            if state["tries"][row] >= TRIES:
                _note(data, row, "a weekly drill row could not be run")
                _leave(state, row, "empty")
        save(data, state)
    state["held"] = why
    if not state["left"]:
        state["finished"] = time.time()
    save(data, state)
    print(f"weekly drill: {summary(state)}", flush=True)
    return 0


def wrong(state: dict) -> list[str]:
    return [r for r, colour in state.get("done", {}).items() if colour != expected(r)]


def summary(state: dict) -> str:
    done, left = len(state.get("done", {})), len(state.get("left", []))
    said = f"{done} of {done + left} rows, {len(wrong(state))} not as they should be"
    if why := state.get("held"):
        said += f"; waits ({why})"
    return said + f"; table: {state.get('dir', '?')}/table.md"


def check(data: Path, now: float) -> str:
    """ "" when all is as it should be (or it is off), else why not."""
    if not switch(data).exists():
        return ""
    state = load(data)
    if not state:
        late = now - switch(data).stat().st_mtime > 3 * 86400
        return "switched on three days ago and no row has run" if late else ""
    if bad := wrong(state):
        return f"{len(bad)} rows of the last round are not as they should be: {', '.join(bad[:5])}"
    if state["left"] and now - state["last"] > 3 * 86400:
        return "the round has not got on for three nights"
    if not state["left"] and now - state["started"] > EVERY_S + 2 * 86400:
        return "no round has begun for over a week"
    return ""


def main(argv: list[str]) -> int:
    any_time = "--any-time" in argv
    args = [a for a in argv if a != "--any-time"]
    data = data_dir()
    if not args:
        return go(data, any_time)
    if args[0] == "one" and len(args) == 3:
        return one(args[1], Path(args[2]), data, any_time)
    if args == ["check"]:
        why = check(data, time.time())
        print(why or "weekly drill: as it should be")
        return 1 if why else 0
    if args == ["show"]:
        state = load(data)
        on = "on" if switch(data).exists() else "off"
        print(f"weekly drill: {on}; {summary(state) if state else 'no round yet'}")
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
