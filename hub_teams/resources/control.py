"""RM-7: the manager's Pause, and the switches that fall back to practice after an update. Local files only, so both work with
the hub down and survive a restart of the machine.

    python -m hub_teams.resources.control status | pause | resume | on KIND | off KIND

PAUSE (`pause.json` in the supervisor's folder) stops every action of the manager; the watching goes on. Every action asks
`paused` right before it acts, not only when its pass starts. No file: not paused. A file that cannot be read or understood:
PAUSED. The button on the console is the same switch: the supervisor writes the order into the file (`apply_order`).

SWITCHES (`switches.json`): an action is real only while BOTH Agent Hub leads have switched its kind on for the code that is
running. "Its code" is a fingerprint of the files in FILES below; any change to one of them is another fingerprint, and the
kind is in practice again until both have switched it on anew. Who switched it on, when and at which fingerprint is kept
(`switches.jsonl` keeps the history). A switches file that cannot be read: nothing is on."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import sys
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PAUSE, SWITCHES, HISTORY = "pause.json", "switches.json", "switches.jsonl"
ROOT = Path(__file__).resolve().parents[2]  # the checkout whose code is running
_ALL = ("hub_teams/resources/control.py", "scripts/resources_clean.py", "scripts/disk_sweep.py")
# kind of action -> the files it acts by (code and rules). A new kind of action is added here with its files
FILES = {
    "trim": _ALL,
    "folders": (*_ALL, "foundry/ship/worktrees.py"),
    "caches": (*_ALL, "foundry/ship/worktrees.py"),
}
APPROVERS = (
    "lead,agent-hub-2-lead-1"  # the two Agent Hub leads; $RESOURCES_SWITCH_APPROVERS says otherwise
)
RESUME_ORDER_S = 600  # onto a file that cannot be read, only a resume this recent counts


def approvers() -> tuple[str, ...]:
    said = os.environ.get("RESOURCES_SWITCH_APPROVERS", "").strip() or APPROVERS
    return tuple(x.strip() for x in said.split(",") if x.strip())


def _iso(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _at(iso: Any) -> float:
    try:
        return datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


@contextlib.contextmanager
def _locked(folder: Path, name: str) -> Iterator[None]:
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / f"{name}.lock").open("w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def _write(path: Path, doc: dict[str, Any]) -> None:
    tmp = path.with_suffix(f".{os.getpid()}")
    tmp.write_text(json.dumps(doc))
    os.replace(tmp, path)


# ---------------------------------------------------------------------------------------------- pause
def pause_state(folder: Path) -> dict[str, Any]:
    """{"paused", "at", "by"}: what the file says now. `at` is when it was last changed, None when never or not known."""
    try:
        d = json.loads((folder / PAUSE).read_text())
        if isinstance(d, dict) and isinstance(d.get("paused"), bool):
            return {"paused": d["paused"], "at": str(d.get("at") or "") or None, "by": str(d.get("by") or "")[:70]}  # fmt: skip
    except FileNotFoundError:
        return {"paused": False, "at": None, "by": ""}
    except (OSError, ValueError):
        pass
    return {"paused": True, "at": None, "by": "an unreadable pause file"}


def paused(folder: Path) -> bool:
    return bool(pause_state(folder)["paused"])


def set_pause(folder: Path, on: bool, by: str, at: float | None = None) -> None:
    with _locked(folder, PAUSE):
        _write(folder / PAUSE, {"paused": on, "at": _iso(time.time() if at is None else at), "by": by[:70]})  # fmt: skip


def apply_order(folder: Path, order: Any, now: float) -> bool:
    """The console's order into the file, when it is newer than what the file holds: the later of button and command wins.
    An unreadable file takes a pause, and a resume only while the order is fresh: an old one must not wake the manager."""
    if not isinstance(order, dict) or not isinstance(order.get("paused"), bool):
        return False
    at = _at(order.get("at"))
    have = pause_state(folder)
    if not at or at <= _at(have["at"]):
        return False
    unreadable = have["paused"] and have["at"] is None
    if unreadable and not order["paused"] and now - at > RESUME_ORDER_S:
        return False
    set_pause(folder, order["paused"], str(order.get("by") or "the console"), at)
    return True


# ---------------------------------------------------------------------------------------------- switches
def fingerprint(kind: str, root: Path = ROOT) -> str:
    """ "" when a file of the kind cannot be read: that never counts as switched on."""
    h = hashlib.sha256()
    try:
        for name in FILES[kind]:
            data = (root / name).read_bytes()
            h.update(f"{name}\0{len(data)}\0".encode() + data)
    except (OSError, KeyError):
        return ""
    return h.hexdigest()[:16]


def _switches(folder: Path) -> dict[str, Any]:
    try:
        d = json.loads((folder / SWITCHES).read_text())
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def switched_on(folder: Path, kind: str, root: Path = ROOT) -> bool:
    record = _switches(folder).get(kind)
    now = fingerprint(kind, root)
    if not now or not isinstance(record, dict) or record.get("fingerprint") != now:
        return False
    by = record.get("by")
    need = approvers()
    return bool(need) and isinstance(by, dict) and all(who in by for who in need)


def _history(folder: Path, what: str, kind: str, who: str, mark: str) -> None:
    with (folder / HISTORY).open("a") as f:
        f.write(json.dumps({"at": _iso(time.time()), "what": what, "kind": kind, "by": who, "fingerprint": mark}) + "\n")  # fmt: skip


def switch(folder: Path, kind: str, who: str, on: bool, root: Path = ROOT) -> tuple[bool, str]:
    """One lead's switch. (done, what to say)."""
    if kind not in FILES:
        return False, f"no such kind of action; one of: {', '.join(FILES)}"
    if who not in approvers():
        return False, f"only {' and '.join(approvers())} switch an action"
    mark = fingerprint(kind, root)
    if on and not mark:
        return False, f"the files of {kind} cannot be read: nothing changed"
    with _locked(folder, SWITCHES):
        all_ = _switches(folder)
        record = all_.get(kind)
        if not isinstance(record, dict):
            record = {}
        if not on:
            all_.pop(kind, None)
        else:
            by = record.get("by") if record.get("fingerprint") == mark else None
            by = dict(by) if isinstance(by, dict) else {}
            by.setdefault(who, _iso(time.time()))
            all_[kind] = {"fingerprint": mark, "by": by, "root": str(root)}
        _write(folder / SWITCHES, all_)
        _history(folder, "on" if on else "off", kind, who, mark)
    if not on:
        return True, f"{kind}: off, in practice"
    if switched_on(folder, kind, root):
        return True, f"{kind}: ON for fingerprint {mark}. Tell Ayman."
    waiting = [x for x in approvers() if x not in _switches(folder)[kind]["by"]]
    return (
        True,
        f"{kind}: noted for fingerprint {mark}; still in practice until {' and '.join(waiting)} switches it on too",
    )


def switches(folder: Path, root: Path = ROOT) -> dict[str, dict[str, Any]]:
    """Per kind: is it on for the running code, and what is on record."""
    all_ = _switches(folder)
    return {
        kind: {
            "on": switched_on(folder, kind, root),
            "fingerprint": fingerprint(kind, root),
            "record": all_.get(kind),
        }
        for kind in FILES
    }


def main(argv: list[str]) -> int:
    from hub_teams import registry  # here: the module itself needs nothing of the supervisor

    folder = registry.state_dir()
    who = os.environ.get("AGENT_TEAM_AGENT") or "local command"
    match argv:
        case ["status"]:
            print(json.dumps({"pause": pause_state(folder), "switches": switches(folder), "code": str(ROOT)}, indent=1))  # fmt: skip
            return 0
        case ["pause" | "resume" as word]:
            set_pause(folder, word == "pause", who)
            print("paused: no action runs, the watching goes on" if word == "pause" else "resumed")
            return 0
        case ["on" | "off" as word, kind]:
            done, said = switch(folder, kind, who, word == "on")
            print(said)
            return 0 if done else 2
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
