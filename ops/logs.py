"""Log rotation without sudo: launchd never rotates StandardOutPath, so the nightly backup job does it
(copy-truncate: the service keeps its open file descriptor). Keeps 5 old files of up to 10 MB."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

MAX_BYTES = 10 * 1024 * 1024
KEEP = 5


def rotate_logs(logs: Path, max_bytes: int = MAX_BYTES, keep: int = KEEP) -> list[str]:
    done: list[str] = []
    if not logs.is_dir():
        return done
    for p in sorted(logs.glob("*.log")):
        if not p.is_file() or p.is_symlink() or p.stat().st_size <= max_bytes:
            continue
        for i in range(keep - 1, 0, -1):  # .4 -> .5, ... .1 -> .2 (the oldest falls off)
            src, dst = p.with_name(f"{p.name}.{i}"), p.with_name(f"{p.name}.{i + 1}")
            if src.exists():
                os.replace(src, dst)
        first = p.with_name(p.name + ".1")
        shutil.copyfile(p, first)
        os.chmod(first, 0o600)
        with open(p, "r+b") as f:
            f.truncate(0)
        done.append(p.name)
    return done
