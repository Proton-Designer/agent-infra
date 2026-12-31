"""SIGNIN-WARN: a claude.ai login has a fixed end date (using Claude Code does not move it), and every session of that account
stops together when it is reached. So the host looks at each account on this machine and says so BEFORE: 7, 3 and 1 days
before, when it can end at any time, and when it is signed out (which covers every session of the account, in a team or not).

Only `loggedIn`, `authMethod` and `loginExpiresAt` of `claude auth status` are read: its other fields name the person, and no
credential is ever read, copied or changed. Each thing is said once; the record is on disk, so a restart does not say it again."""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from hub_teams import accounts

STEPS = (7, 3, 1)  # days before the login may first end
# The command names the LAST day; its own text form says "between" that day and 3 days earlier (seen on 31 Dec 2026).
WINDOW = timedelta(days=3)
RENEWED = timedelta(days=1)  # an end date that moved by more than this is a new login
# A variable that would make the command answer about something else than the folder's stored login.
OVERRIDES = ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")  # fmt: skip
OUT = "out"


@dataclass(frozen=True)
class Status:
    logged_in: bool
    expires: datetime | None  # None: the command names no end date


def read(label: str, claude: str = "claude", run: Callable[..., Any] = subprocess.run) -> Status | None:  # fmt: skip
    """The account's stored login; None when it cannot be told (then nothing is said)."""
    env = {k: v for k, v in os.environ.items() if k not in OVERRIDES}
    if folder := accounts.team_folder(label):
        env["CLAUDE_CONFIG_DIR"] = str(folder)
    try:
        done = run([claude, "auth", "status", "--json"], capture_output=True, text=True, timeout=30, check=False, env=env, cwd=Path.home())  # fmt: skip
        out = json.loads(done.stdout)
        if not isinstance(out, dict) or not isinstance(out.get("loggedIn"), bool):
            return None
        ends = out.get("loginExpiresAt") if out.get("authMethod") == "claude.ai" else None
        expires = datetime.fromisoformat(ends.replace("Z", "+00:00")) if ends else None
        return Status(out["loggedIn"], expires if expires and expires.tzinfo else None)
    except (OSError, ValueError, TypeError, AttributeError, subprocess.SubprocessError):
        return None


def labels(known: dict[str, Any]) -> list[str]:
    """The first account, every other folder that is signed in, and every one that once was (a logout may empty its file)."""
    home = Path.home()
    found = {accounts.MAIN}
    for folder in home.glob(".claude-*"):
        label = folder.name[1:]
        if accounts.LABEL.fullmatch(label) and folder.is_dir() and (label in known or not accounts.not_ready(label)):  # fmt: skip
            found.add(label)
    return sorted(found)


def due(entry: dict[str, Any], status: Status, now: datetime) -> tuple[int | str | None, dict[str, Any]]:  # fmt: skip
    """(what to say now: days left to warn for, 0 = it can end any time, "out", or None; the record to keep)."""
    seen, said, until = bool(entry.get("seen")), entry.get("said"), entry.get("until")
    out = not status.logged_in or (status.expires is not None and status.expires <= now)
    if out:
        if not seen or said == OUT:  # an account nobody ever signed in here is not an outage
            return None, entry
        return OUT, {"seen": True, "said": OUT, "until": until}
    if said == OUT:
        said = None
    if status.expires is None:
        return None, {"seen": True, "said": said, "until": until}
    if until is None or abs(status.expires - datetime.fromisoformat(until)) > RENEWED:
        said, until = None, status.expires.isoformat()
    days = (status.expires - WINDOW - now) / timedelta(days=1)
    step = 0 if days <= 0 else min((s for s in STEPS if days <= s), default=None)
    if step is None or (said is not None and step >= said):
        return None, {"seen": True, "said": said, "until": until}
    return step, {"seen": True, "said": step, "until": until}


def text(label: str, host: str, what: int | str, status: Status) -> str:
    folder = accounts.team_folder(label)
    command = (
        f"CLAUDE_CONFIG_DIR=~/{folder.name} claude auth login" if folder else "claude auth login"
    )
    fix = f"open Terminal on {host} and run `{command}` (same account as before)."
    who = f"the Claude account '{label}' on {host}"
    if what == OUT or status.expires is None:
        return f"Signed out: {who}. Its agents cannot work until you sign in: {fix}"
    first, last = (f"{d.astimezone():%-d %b}" for d in (status.expires - WINDOW, status.expires))
    if what == 0:
        return f"The sign-in of {who} can end at any time now (by {last}). Renew it: {fix}"
    return f"The sign-in of {who} ends between {first} and {last}. Renew it before then: {fix}"


def check(
    record: Path,
    host: str,
    now: datetime,
    send: Callable[[str, dict[str, Any]], None],
    read: Callable[[str], Status | None] = read,
) -> list[str]:
    """One look at every account; returns the labels something was said about. A send that fails leaves that account's record
    as it was, so it is said at the next look."""
    try:
        state = json.loads(record.read_text())
        state = state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        state = {}
    said: list[str] = []
    for label in labels(state):
        status = read(label)
        if status is None:
            continue
        entry = state.get(label)
        what, new = due(entry if isinstance(entry, dict) else {}, status, now)
        if what is not None:
            send(text(label, host, what, status), {"kind": "claude_signin", "host": host, "account": label})  # fmt: skip
            said.append(label)
        if new != entry:
            state[label] = new
            record.write_text(json.dumps(state))
    return said
