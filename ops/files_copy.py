"""The other half of the backup: what hub.db does not hold. Once a day, files of messages (hub/attachments), prod.env and our
launchd plists go into backups/files/<day>, the newest KEEP days of which stay.

The copy is a clone (`cp -c` on APFS): it takes no room until a file changes, and it holds when the original is deleted or
overwritten. It lies on the same disk, so it is no help against a lost disk; nor are the database's backups. The secrets folder is
left out on purpose. Putting one back is done by hand: docs/runbooks/production.md, "Files and settings"."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from ops.paths import LABEL_PREFIX, Layout

KEEP = 14
DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def folder(lay: Layout) -> Path:
    return lay.data / "backups" / "files"


def _clone(src: Path, to: Path) -> None:
    if sys.platform == "darwin":
        # -c: a clone where the disk can, a plain copy where it cannot; -R keeps a link a link
        got = subprocess.run(["/bin/cp", "-cRp", str(src), str(to)], capture_output=True)
        if got.returncode != 0:
            raise OSError(f"cp ended with {got.returncode}")
    elif src.is_dir():
        shutil.copytree(src, to, symlinks=True)
    else:
        shutil.copy2(src, to)


def days(at: Path) -> list[Path]:
    """Our copies, oldest first. Nothing else in there is ever touched."""
    if not at.is_dir():
        return []
    return sorted(p for p in at.iterdir() if DAY.match(p.name) and p.is_dir() and not p.is_symlink())  # fmt: skip


def take(lay: Layout, now: datetime | None = None) -> str:
    """Today's copy, whole or not at all; a second call on the same day does nothing. The line for the log."""
    at = folder(lay)
    at.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(at, 0o700)
    to = at / f"{(now or datetime.now()):%Y-%m-%d}"
    if to.exists():
        return f"files: {to.name} is there already"
    half = at / f".{to.name}.partial"
    for cut_off in at.glob(".????-??-??.partial"):  # of a run that was killed
        if not cut_off.is_symlink():
            shutil.rmtree(cut_off, ignore_errors=True)
    half.mkdir(mode=0o700)
    try:
        files = lay.hub_db.parent / "attachments"
        if files.is_dir():
            _clone(files, half / "attachments")
        if lay.prod_env.is_file():
            _clone(lay.prod_env, half / "prod.env")
        (half / "LaunchAgents").mkdir(mode=0o700)
        for plist in sorted(lay.agents.glob(f"{LABEL_PREFIX}.*.plist")):
            _clone(plist, half / "LaunchAgents" / plist.name)
        os.replace(half, to)
    except BaseException:
        shutil.rmtree(half, ignore_errors=True)
        raise
    old = days(at)[:-KEEP]
    for p in old:
        shutil.rmtree(p, ignore_errors=True)
    n = sum(1 for p in to.rglob("*") if p.is_file())
    return f"files: {to.name} ok, {n} file(s); {len(old)} old day(s) removed"
