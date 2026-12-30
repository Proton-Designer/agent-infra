"""TWO-ACCOUNTS: which Claude config folder an always-on service runs under. One file, one line per service,
`service=/full/folder`; no line, no file = the default (~/.claude), as before. Written by scripts/claude_account.py, read by
scripts/librarian.sh, the hub's librarian gate and Jarvis. Standard library only (the script loads this file on its own)."""

from __future__ import annotations

import os
import re
from pathlib import Path

SERVICES = ("librarian", "jarvis-orch", "jarvis-haiku", "jarvis-nightly")
_FOLDER = re.compile(r"/[A-Za-z0-9._/@+-]+")


def path() -> Path:
    return Path(
        os.environ.get("CLAUDE_ACCOUNTS_FILE") or "~/.agent-infra/claude-accounts"
    ).expanduser()


def folder(service: str, file: Path | None = None) -> Path | None:
    """The folder the service is switched to, None for the default. A line that is not a plain full path counts as none."""
    try:
        lines = (file or path()).read_text().splitlines()
    except OSError:
        return None
    for line in lines:
        name, eq, value = line.partition("=")
        if eq and name.strip() == service and _FOLDER.fullmatch(value.strip()):
            return Path(value.strip())
    return None
