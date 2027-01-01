"""OFF-NOTES: "this job is off on purpose", written down by whoever switches a job off, so that whoever loads missing jobs
again (the keeper) does not undo it, and does load one that was only forgotten. `<data>/run/off/<label>.json`:
{by, why, pid, start, boot, until}. Standard library only, run as `python3 -I -S ops/offnote.py` from shell.

A note counts while it is not expired AND (the program that wrote it still runs, or it is an open-ended stop: `until` null).
So a reload that was killed half way, or that failed (`until` = then), leaves a note that says nothing: the job should run."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import supervise  # the same process table and boot number as the wrapper's record  # noqa: E402

RELOAD_S = 600  # a reload that takes longer than this is no longer a reason to leave the job alone


def folder() -> str:
    if own := os.environ.get("AGENT_INFRA_OFF_DIR"):
        return own
    data = os.environ.get("AGENT_INFRA_DATA") or os.path.expanduser(
        "~/Library/Application Support/agent-infra"
    )
    return os.path.join(data, "run", "off")


def path_of(label: str) -> str:
    if not label or "/" in label or label.startswith("."):
        raise ValueError(f"not a job label: {label!r}")
    return os.path.join(folder(), f"{label}.json")


def write(label: str, why: str, until: float | None, pid: int) -> None:
    got = supervise.processes().get(pid)
    note = {
        "by": os.environ.get("AGENT_TEAM_AGENT") or os.environ.get("USER") or "unknown",
        "why": " ".join(why.split())[:200],
        "pid": pid,
        "start": got[1] if got else None,
        "boot": supervise.boot_session(),
        "until": None if until is None else int(until),
    }
    path = path_of(label)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = f"{path}.{os.getpid()}"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump(note, f)
    os.replace(tmp, path)


def read(label: str) -> dict | None:
    try:
        with open(path_of(label)) as f:
            got = json.load(f)
    except (OSError, ValueError):
        return None
    return got if isinstance(got, dict) and "until" in got else None


def counts(
    note: dict | None, now: float | None = None, table: dict | None = None, boot: str | None = None
) -> bool:
    """Is the job off on purpose? See the module's first lines."""
    if not note:
        return False
    until = note.get("until")
    if until is None:
        return True
    if (time.time() if now is None else now) >= until:
        return False
    boot = supervise.boot_session() if boot is None else boot
    table = supervise.processes() if table is None else table
    if (
        not table or not boot
    ):  # cannot tell whether the writer lives: leave the job alone until the note expires
        return True
    writer = table.get(note.get("pid"))
    return note.get("boot") == boot and writer is not None and writer[1] == note.get("start")


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="offnote")
    p.add_argument("verb", choices=("write", "clear", "counts"))
    p.add_argument("label")
    p.add_argument("--why", default="")
    p.add_argument("--until", default="open", help="open | now | +seconds")
    p.add_argument("--pid", type=int, default=0, help="the program that switches the job off")
    a = p.parse_args(argv)
    if a.verb == "clear":
        try:
            os.unlink(path_of(a.label))
        except FileNotFoundError:
            pass
        return 0
    if a.verb == "counts":
        return 0 if counts(read(a.label)) else 1
    until = (
        None
        if a.until == "open"
        else time.time() + (0 if a.until == "now" else int(a.until.lstrip("+")))
    )
    write(a.label, a.why, until, a.pid or os.getppid())
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
