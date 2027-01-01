"""SIGNS OF LIFE (phase 4): a program that answers no address leaves `<data>/run/beats/<service>.json`, one time for each of its
loops, written only after a pass that did its work; the keeper (ops/keeper_look.py) reads it. Standard library only, and no syntax
newer than Python 3.9.

    beats.start("team-supervisor", ["main", ...])   once, by the real program only, before anything that may hang
    beats.beat("team-supervisor", "main")           after a good pass

Without `start` in this process `beat` does nothing: a one-off command that runs the same code writes nothing. Nothing is
written at all by a test run, or by a copy with its own state folder, that did not say where its data folder is. Times are `time.monotonic` (it stands still while the Mac
sleeps and is the same clock for every process of one boot). Written at most every 10 s, whole and swapped in; nothing here
ever raises. From shell (scripts/librarian.sh): python3 -I -S ops/beats.py <service> <part> --pid $$ [--start]"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
import threading
import time

try:  # the boot number, as the wrapper's record has it
    from ops import supervise
except (
    ImportError
):  # run as a file (`python3 -I -S ops/beats.py`): appended, so that it hides nobody's module
    sys.path.append(os.path.dirname(os.path.abspath(__file__)))
    import supervise  # noqa: E402

EVERY_S = 10.0
_lock = threading.Lock()
_mine: dict = {}  # service -> {"pid", "parts", "written"}


def path_of(service: str) -> str:
    data = os.environ.get("AGENT_INFRA_DATA") or os.path.expanduser(
        "~/Library/Application Support/agent-infra"
    )
    return os.path.join(data, "run", "beats", f"{service}.json")


def _elsewhere() -> bool:
    """A test, or a copy, that did not say where its data is: writing would go over the live program's sign."""
    if os.environ.get("AGENT_INFRA_DATA"):
        return False
    return "pytest" in sys.modules or any(
        os.environ.get(k) for k in ("TEAMS_STATE_DIR", "PYTEST_CURRENT_TEST")
    )


def read(service: str) -> dict:
    try:
        with open(path_of(service)) as f:
            got = json.load(f)
    except (OSError, ValueError):
        return {}
    return got if isinstance(got, dict) and isinstance(got.get("parts"), dict) else {}


def _write(service: str, pid: int, parts: dict) -> None:
    path = path_of(service)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    doc = {
        "at": time.time(),
        "mono": time.monotonic(),
        "boot": supervise.boot_session(),
        "pid": pid,
        "parts": parts,
    }
    tmp = f"{path}.{os.getpid()}"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump(doc, f)
    os.replace(tmp, path)


def start(service: str, parts: list) -> None:
    """From now on this process leaves the sign of `service`: every part counts from this moment."""
    if _elsewhere():
        return
    with _lock, contextlib.suppress(Exception):
        now = time.monotonic()
        mine = _mine[service] = {
            "pid": os.getpid(),
            "parts": {p: now for p in parts},
            "written": now,
        }
        _write(service, mine["pid"], mine["parts"])


def beat(service: str, part: str) -> None:
    mine = _mine.get(service)
    if mine is None:
        return
    with _lock, contextlib.suppress(Exception):
        now = time.monotonic()
        mine["parts"][part] = now
        if now - mine["written"] >= EVERY_S:
            mine["written"] = now
            _write(service, mine["pid"], mine["parts"])


def main(argv: list) -> int:
    p = argparse.ArgumentParser(prog="beats.py")
    p.add_argument("service")
    p.add_argument("part")
    p.add_argument("--pid", type=int, required=True, help="the program whose sign this is")
    p.add_argument("--start", action="store_true", help="forget what an earlier run wrote")
    a = p.parse_args(argv)
    if _elsewhere():
        return 0
    parts = {} if a.start else read(a.service).get("parts", {})
    parts[a.part] = time.monotonic()
    with contextlib.suppress(Exception):
        _write(a.service, a.pid, parts)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
