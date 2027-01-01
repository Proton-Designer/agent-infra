"""SIGNIN-WARN: a claude.ai login has a fixed end date (using Claude Code does not move it), and every session of that account
stops together when it is reached. So the host looks at each account on this machine and says so BEFORE: 3 and 2 days
before, when it can end at any time, and when it is signed out (which covers every session of the account, in a team or not).
"Signed out" takes two looks in a row (a date that has passed needs no second one) and is not repeated for an account within
6 hours: a status that comes and goes would otherwise be news every time. What each look could read is logged when it changes,
so a login the supervisor cannot read does not fail in silence. A look costs about 0.05 s and 105 MB for a moment per account.

For the warnings only `loggedIn`, `authMethod` and `loginExpiresAt` of `claude auth status` are read. A sign-in from the hub
(signin_flow) also compares who was signed in before and after, here in memory only. No credential is ever read or copied. Each thing is said once; the record is on disk, so a restart does not say it again."""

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

STEPS = (3, 2)  # days before the login may first end
# The command names the LAST day; its own text form says "between" that day and 3 days earlier (seen on 31 Dec 2026).
WINDOW = timedelta(days=3)
RENEWED = timedelta(days=1)  # an end date that moved by more than this is a new login
# A variable that would make the command answer about something else than the folder's stored login.
OVERRIDES = ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")  # fmt: skip
OUT = "out"
OUT_LOOKS = 2  # in a row, before it is believed
OUT_QUIET = timedelta(hours=6)


@dataclass(frozen=True)
class Status:
    logged_in: bool
    expires: datetime | None  # None: the command names no end date


def environment(label: str) -> dict[str, str]:
    """What `claude` is run with for this account: nothing that would make it answer about another login than the folder's."""
    env = {k: v for k, v in os.environ.items() if k not in OVERRIDES}
    if folder := accounts.team_folder(label):
        env["CLAUDE_CONFIG_DIR"] = str(folder)
    return env


def _ask(label: str, claude: str, run: Callable[..., Any]) -> dict[str, Any] | None:
    try:
        done = run([claude, "auth", "status", "--json"], capture_output=True, text=True, timeout=30, check=False, env=environment(label), cwd=Path.home())  # fmt: skip
        out = json.loads(done.stdout)
    except (OSError, ValueError, TypeError, AttributeError, subprocess.SubprocessError):
        return None
    return out if isinstance(out, dict) and isinstance(out.get("loggedIn"), bool) else None


def _status(out: dict[str, Any] | None) -> Status | None:
    if out is None:
        return None
    try:
        ends = out.get("loginExpiresAt") if out.get("authMethod") == "claude.ai" else None
        expires = datetime.fromisoformat(ends.replace("Z", "+00:00")) if ends else None
    except (ValueError, TypeError, AttributeError):
        return None
    return Status(out["loggedIn"], expires if expires and expires.tzinfo else None)


def read(label: str, claude: str = "claude", run: Callable[..., Any] = subprocess.run) -> Status | None:  # fmt: skip
    """The account's stored login; None when it cannot be told (then nothing is said)."""
    return _status(_ask(label, claude, run))


def _who(email: Any, org: Any) -> tuple[str, str] | None:
    return (email.lower(), str(org or "")) if isinstance(email, str) and email else None


def look(label: str, claude: str = "claude", run: Callable[..., Any] = subprocess.run) -> tuple[Status | None, tuple[str, str] | None]:  # fmt: skip
    """The login and WHOSE it is, to tell afterwards that the same person signed in again. The second part is compared and
    dropped: never logged, sent or stored. A folder that is signed out still names its last account in its own settings file."""
    out = _ask(label, claude, run)
    who = _who(out.get("email"), out.get("orgId")) if out else None
    if who is None:
        folder = accounts.team_folder(label) or Path.home()
        try:
            was = json.loads((folder / ".claude.json").read_bytes()).get("oauthAccount") or {}
            who = _who(was.get("emailAddress"), was.get("organizationUuid"))
        except (OSError, ValueError, AttributeError):
            pass
    return _status(out), who


def _when(value: Any) -> datetime | None:
    """A time from the record; None when it is absent or damaged."""
    try:
        at = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return at if at.tzinfo else None


def labels(known: dict[str, Any]) -> list[str]:
    """The first account, every other folder that is signed in, and every one that once was (a logout may empty its file)."""
    home = Path.home()
    found = {accounts.MAIN}
    for folder in home.glob(".claude-*"):
        label = folder.name[1:]
        if accounts.LABEL.fullmatch(label) and folder.is_dir() and (label in known or not accounts.not_ready(label)):  # fmt: skip
            found.add(label)
    return sorted(found)


def offered(known: dict[str, Any]) -> list[str]:
    """What the hub may sign in: the above, and a folder Claude has been run in but nobody signed in yet. A folder without
    Claude's own settings file is some other tool's. Nothing is ever warned about those (`labels`)."""
    found = set(labels(known))
    for folder in Path.home().glob(".claude-*"):
        if accounts.LABEL.fullmatch(folder.name[1:]) and (folder / ".claude.json").is_file():
            found.add(folder.name[1:])
    return sorted(found)


def due(entry: dict[str, Any], status: Status, now: datetime) -> tuple[int | str | None, dict[str, Any]]:  # fmt: skip
    """(what to say now: days left to warn for, 0 = it can end any time, "out", or None; the record to keep)."""
    seen, said = bool(entry.get("seen")), entry.get("said")
    said = said if said == OUT or isinstance(said, int) else None
    until, told = (
        _when(entry.get("until")),
        _when(entry.get("told")),
    )  # told: "signed out" last said
    kept = {k: entry[k] for k in ("seen", "until", "told", "view") if k in entry}
    out = not status.logged_in or (status.expires is not None and status.expires <= now)
    if out:
        if not seen or said == OUT:  # an account nobody ever signed in here is not an outage
            return None, entry
        looks = entry.get("looks")
        looks = (looks if isinstance(looks, int) else 0) + 1
        ends = status.expires or until
        passed = ends is not None and ends <= now
        quiet = told is not None and now - told < OUT_QUIET
        if (looks < OUT_LOOKS and not passed) or quiet:
            return None, {**kept, "said": said, "looks": looks}
        return OUT, {**kept, "said": OUT, "told": now.isoformat()}
    said = None if said == OUT else said
    kept["seen"] = True
    if status.expires is None:
        return None, {**kept, "said": said}
    if until is None or abs(status.expires - until) > RENEWED:
        said, kept["until"] = None, status.expires.isoformat()
    days = (status.expires - WINDOW - now) / timedelta(days=1)
    step = 0 if days <= 0 else min((s for s in STEPS if days <= s), default=None)
    if step is None or (said is not None and step >= said):
        return None, {**kept, "said": said}
    return step, {**kept, "said": step}


def view(status: Status | None, now: datetime) -> list[Any]:
    """[readable, signed in, whole days before the login may first end]: what a look could tell, and no more."""
    if status is None:
        return [False, None, None]
    days = None if status.expires is None else (status.expires - WINDOW - now) // timedelta(days=1)
    return [True, status.logged_in, days]


def text(label: str, host: str, what: int | str, status: Status, name: str = "") -> str:
    fix = "in the hub, open Claude accounts and tap Sign in again."
    who = f"the Claude account {name or repr(label)} on {host}"
    if what == OUT or status.expires is None:
        return f"Signed out: {who}. Its agents cannot work until you sign in again: {fix}"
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
    names: dict[str, str] | None = None,
    log: Callable[..., None] = lambda *a, **kw: None,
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
        old = state.get(label)
        entry = old if isinstance(old, dict) else {}
        seen_now = view(status, now)
        if entry.get("view") != seen_now:
            readable, signed_in, days = seen_now
            log("signin_state", account=label, readable=readable, signed_in=signed_in, days_left=days)  # fmt: skip
            entry = {**entry, "view": seen_now}
            state[label] = entry
            _save(record, state)
        if status is None:
            continue
        what, new = due(entry, status, now)
        if what is not None:
            line = text(label, host, what, status, (names or {}).get(label, ""))
            send(line, {"kind": "claude_signin", "host": host, "account": label})
            said.append(label)
        if new != entry:
            state[label] = new
            _save(record, state)
    return said


def _save(record: Path, state: dict[str, Any]) -> None:
    """In one swap: a half-written record would forget that an account was ever signed in."""
    tmp = record.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    os.replace(tmp, record)
