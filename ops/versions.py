"""START-CHAIN I10 and I11: which versions of what the services stand on, and what changed. A deploy and the nightly self-test
note them in <data>/run/versions.json; an incident within a day of a change names it (ops/incidents.py).

Nothing is run to find them out: each is read off where the installed file points (brew's `opt` links, the claude launcher's
link), so a broken tool cannot hang the look. Standard library only, Python 3.9 reads it."""

from __future__ import annotations

import json
import os
import platform
import re
import time

from ops.incidents import DAY_S, changed, words
from ops.incidents import VERSIONS as FILE

BREW = "/opt/homebrew/opt"
BREW_TOOLS = ("uv", "tmux", "neo4j", "tailscale")
KEEP_S = 30 * DAY_S
__all__ = ["BREW", "DAY_S", "changed", "current", "note", "words"]
_VERSION = re.compile(r"^[0-9][0-9A-Za-z._+-]{0,40}$")


def _of(link: str) -> str:
    """The version a link points at (`../Cellar/tmux/3.5a`, `.../claude/versions/2.1.3`); "" when there is none to read. Only
    the first link: Claude's version is itself a link, into an app bundle whose file is called `claude`."""
    if not (os.path.islink(link) and os.path.exists(link)):
        return ""
    name = os.path.basename(os.readlink(link).rstrip("/"))
    return name if _VERSION.match(name) else ""


def current(home: str, brew: str = BREW) -> dict[str, str]:
    found = {tool: _of(os.path.join(brew, tool)) for tool in BREW_TOOLS}
    found["claude"] = _of(os.path.join(home, ".local", "bin", "claude"))
    found["python"] = platform.python_version()
    return {k: v for k, v in found.items() if v}


def _read(run_dir: str) -> dict:
    try:
        with open(os.path.join(run_dir, FILE)) as f:
            got = json.load(f)
        return got if isinstance(got, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def note(run_dir: str, found: dict[str, str], now: float | None = None) -> None:
    """Keeps what was found, and every change against the last look. The first look has nothing to compare with."""
    now = time.time() if now is None else now
    old = _read(run_dir)
    before = old.get("versions")
    changes = [c for c in old.get("changes") or [] if now - c["at"] < KEEP_S]
    if isinstance(before, dict):
        changes += [
            {"at": now, "tool": k, "from": v, "to": found.get(k, "gone")}
            for k, v in sorted(before.items())
            if found.get(k) != v
        ]
    os.makedirs(run_dir, mode=0o700, exist_ok=True)
    tmp = os.path.join(run_dir, f".{FILE}.{os.getpid()}")
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump({"versions": found, "changes": changes}, f)
    os.replace(tmp, os.path.join(run_dir, FILE))
