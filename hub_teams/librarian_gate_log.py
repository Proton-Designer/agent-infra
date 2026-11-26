"""The librarian gate's decision log (TASK-227): a small JSON file the hub writes and `brain doctor` reads, so the Brain needs no
access to the hub's database. Standard library only. Reasons are fixed sentences and numbers: no message or note text."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

DEFAULT_PATH = "~/.local/state/agent-hub/librarian-gate.json"
KEEP = 200


def read(path: Path) -> list[dict[str, Any]]:
    try:
        rows = json.loads(Path(path).expanduser().read_text())
    except (OSError, ValueError):
        return []
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def write(path: Path, rows: list[dict[str, Any]]) -> None:
    path = Path(path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(rows[-KEEP:], f)
    os.replace(tmp, path)


def last(n: int = 10, path: str | None = None) -> list[dict[str, Any]]:
    return read(Path(path or os.environ.get("HUB_LIBRARIAN_GATE_LOG") or DEFAULT_PATH))[-n:]
