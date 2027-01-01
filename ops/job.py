"""A SCHEDULED JOB, NOTED (phase 7): `python ops/job.py <name> --every 26h [--ok 0,1] -- command...`, as its launchd job starts it.

`<data>/run/jobs/<name>.json`: {name, every_s, first, start, end, code, good}: the last start, its end and exit code, and the last
good end. The hub reads these: no good end within `every` plus a third is overdue. A run that ends with another code than --ok
names is a line in the list of incidents, and so is a run that never came to its end (killed, or the Mac went down).

The command always runs and its exit code is passed on: whatever goes wrong with the notes is left alone. Standard library only."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import incidents  # noqa: E402

UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def data_dir() -> str:
    return os.environ.get("AGENT_INFRA_DATA") or os.path.expanduser(
        "~/Library/Application Support/agent-infra"
    )


def seconds(text: str) -> int:
    number, unit = text[:-1], text[-1:]
    if not number.isdigit() or unit not in UNITS or int(number) <= 0:
        raise ValueError(f"not a length of time: {text!r} (30m, 26h, 8d)")
    return int(number) * UNITS[unit]


def read(path: str) -> dict:
    try:
        with open(path) as f:
            got = json.load(f)
    except (OSError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


def write(path: str, value: dict) -> None:
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = f"{path}.{os.getpid()}"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump(value, f)
    os.replace(tmp, path)


def note(run_dir: str, name: str, what: str) -> None:
    with contextlib.suppress(Exception):
        incidents.add(run_dir, f"job:{name}", what, "nothing", False, "job")


def began(run_dir: str, path: str, name: str, every: int, now: float) -> dict:
    before = read(path)
    if before.get("start") and before.get("end") is None:
        note(run_dir, name, "a run of it did not come to its end")
    got = {"name": name, "every_s": every, "first": before.get("first") or now, "start": now,
           "end": None, "code": None, "good": before.get("good")}  # fmt: skip
    write(path, got)
    return got


def ended(run_dir: str, path: str, got: dict, code: int, ok: tuple, now: float) -> None:
    got.update(end=now, code=code, good=now if code in ok else got.get("good"))
    if code not in ok:
        note(run_dir, got["name"], "it ended with an error")
    write(path, got)


def run(name: str, every: int, ok: tuple, command: list) -> int:
    run_dir = os.path.join(data_dir(), "run")
    path = os.path.join(run_dir, "jobs", f"{name}.json")
    got: dict = {}
    try:
        got = began(run_dir, path, name, every, time.time())
    except Exception as e:  # noqa: BLE001
        print(f"job: the start could not be noted ({type(e).__name__})", file=sys.stderr)
    child = subprocess.Popen(command)
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, lambda number, _frame: child.send_signal(number))
    code = child.wait()
    code = 128 - code if code < 0 else code
    if got:
        try:
            ended(run_dir, path, got, code, ok, time.time())
        except Exception as e:  # noqa: BLE001
            print(f"job: the end could not be noted ({type(e).__name__})", file=sys.stderr)
    return code


def main(argv: list) -> int:
    usage = "usage: job.py <name> --every 26h [--ok 0,1] -- command..."
    if "--" not in argv:
        print(usage, file=sys.stderr)
        return 2
    mine, command = argv[: argv.index("--")], argv[argv.index("--") + 1 :]
    options = {mine[i]: mine[i + 1] for i in range(1, len(mine) - 1, 2)}
    name = mine[0] if mine else ""
    if not command or not name or not name.replace("-", "").isalnum() or "--every" not in options:
        print(usage, file=sys.stderr)
        return 2
    ok = tuple(int(x) for x in options.get("--ok", "0").split(","))
    return run(name, seconds(options["--every"]), ok, command)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
