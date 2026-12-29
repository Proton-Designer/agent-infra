#!/usr/bin/env python3
"""Can the user running this read the hub's database? Read-only; docs/runbooks/hub-key-isolation.md says when to run it.

    python3 scripts/check_key_isolation.py [--data DIR]

It tries to open hub.db, its WAL and every backup, the way an agent's shell could, and closes them unread: not one byte of them is
read or shown. Run it as the user the agents run as.
Exit 0: none can be opened. Exit 1: at least one can (each is named). Exit 2: nothing was found there, so nothing is proved.
Standard library only: it must also run for a user without this repo's environment."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

DB_FILES = ("hub.db", "hub.db-wal", "hub.db-shm")


def _default_data() -> Path:  # as ops/paths.py
    return Path(
        os.environ.get("AGENT_INFRA_DATA")
        or Path.home() / "Library" / "Application Support" / "agent-infra"
    )


def _state(path: Path) -> str:
    """open | closed | missing. A folder nobody may look into hides whether the file is there: that is closed."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "closed"
    os.close(fd)
    return "open"


def _listed(folder: Path) -> list[Path]:
    """What stands in the folder, as far as this user may see it (also half-made backups and a database put aside)."""
    try:
        return sorted(p for p in folder.iterdir() if not p.is_dir())
    except OSError:
        return []


def check(data: Path) -> dict[Path, str]:
    hub, backups = data / "hub", data / "backups" / "hub"
    paths = {hub / name for name in DB_FILES} | set(_listed(hub)) | set(_listed(backups))
    found = {p: _state(p) for p in sorted(paths)}
    for folder in (hub, backups):
        if _state(folder) == "closed":
            # may be entered but not listed: a file with another name could be readable and we would not know
            found[folder] = "open" if os.access(folder, os.X_OK) else "closed"
    return {p: s for p, s in found.items() if s != "missing"}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Can this user read the hub's database or its backups?"
    )
    ap.add_argument("--data", type=Path, default=_default_data(), help="the hub's data folder")
    data: Path = ap.parse_args(argv).data
    found = check(data)
    if not found:
        print(f"nothing found under {data}: is --data right? Nothing is proved.")
        return 2
    for path, state in found.items():
        print(f"{'CAN BE READ' if state == 'open' else 'closed'}: {path}")
    bad = sum(s == "open" for s in found.values())
    print(
        f"user {os.getuid()}: {bad} of {len(found)} can be read"
        if bad
        else "isolated: none can be read"
    )
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
