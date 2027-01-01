"""SIGNIN-FROM-HUB: Ayman signs a machine's Claude account in again from the console (agent-hub-night/signin/DESIGN.md).

The console opens an attempt, that machine's supervisor asks for it, runs Claude's own sign-in in a hidden terminal and reports
the link; he pastes the code in the console, and the supervisor types it in. Attempts, link and code live in this process only:
no table, no message, no log line and no audit text ever holds the link or the code. A hub restart forgets them all."""

from __future__ import annotations

import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

TTL_S = 600.0  # one attempt; also how long its result stays on the page
MAX_ACCOUNTS = 8
MAX_NAMES = 40  # agents named as back / not back
# The command names the LAST day a login may end; it can end up to this much sooner (hub_teams/signins.WINDOW).
DUE_WITHIN = timedelta(days=3)  # before the first possible end: Home says so
LABEL = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
CODE = re.compile(r"[!-~]{1,600}")  # printable, no spaces: it is typed into a terminal
_AGENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:@-]{0,63}")
LINK_HOSTS = ("claude.ai", "claude.com")
FINAL = ("done", "failed")
REPORTED = ("starting", "link", "checking", "restarting", *FINAL)
BAD_LINK = "The link it gave was not Claude's own, so it is not shown."
TOO_LONG = "It took more than 10 minutes. Start again."
NO_RESTART_WORD = "Signed in, but the restarts did not report back. Check the Agents page."


def _when(v: Any) -> str | None:
    if not isinstance(v, str) or len(v) > 40:
        return None
    try:
        at = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    return v if at.tzinfo else None


def clean_accounts(v: Any) -> list[dict[str, Any]] | None:
    """The `accounts` of a health report, from known keys only. None: the report has none (an older supervisor, or no look
    yet). Never an e-mail or an organisation: nothing but these five keys is kept."""
    if not isinstance(v, list):
        return None
    out: dict[str, dict[str, Any]] = {}
    for a in v[:MAX_ACCOUNTS]:
        if not isinstance(a, dict):
            continue
        label, signed_in, name = a.get("account"), a.get("signed_in"), a.get("name")
        if not (isinstance(label, str) and LABEL.fullmatch(label) and isinstance(signed_in, bool)):
            continue
        out[label] = {
            "account": label,
            "name": name[:60] if isinstance(name, str) and name.strip() else label,
            "signed_in": signed_in,
            "first_end": _when(a.get("first_end")),
            "last_end": _when(a.get("last_end")),
        }
    return list(out.values())


def due(account: dict[str, Any], now: datetime) -> bool:
    """Signed out, or within three days of the first moment the login can end."""
    if not account["signed_in"]:
        return True
    first = account.get("first_end")
    return bool(first) and datetime.fromisoformat(first.replace("Z", "+00:00")) - now <= DUE_WITHIN


def good_link(v: Any) -> bool:
    if not isinstance(v, str) or len(v) > 2000 or not v.isascii() or not v.isprintable():
        return False
    if " " in v or "\\" in v:
        return False
    try:
        u = urlsplit(v)
        return u.scheme == "https" and u.netloc in LINK_HOSTS
    except ValueError:
        return False


@dataclass
class Attempt:
    id: str
    host: str
    account: str
    started: float
    state: str = "starting"
    link: str = field(default="", repr=False)
    code: str = field(default="", repr=False)  # until the supervisor has asked for it, once
    until: str | None = None
    back: list[str] = field(default_factory=list)
    not_back: list[str] = field(default_factory=list)
    error: str = ""
    ended: float = 0.0

    @property
    def open(self) -> bool:
        return self.state not in FINAL


class Attempts:
    """One attempt per (host, account). The event loop is the only caller, so nothing here needs a lock."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self._by: dict[tuple[str, str], Attempt] = {}

    def _end(self, a: Attempt, state: str, error: str = "") -> None:
        a.state, a.error, a.link, a.code, a.ended = state, error, "", "", self.clock()

    def _sweep(self) -> None:
        now = self.clock()
        for key, a in list(self._by.items()):
            if a.open and now - a.started >= TTL_S:
                self._end(a, "failed", NO_RESTART_WORD if a.state == "restarting" else TOO_LONG)
            elif not a.open and now - a.ended >= TTL_S:
                del self._by[key]

    def get(self, host: str, account: str) -> Attempt | None:
        self._sweep()
        return self._by.get((host, account))

    def start(self, host: str, account: str) -> Attempt:
        """The open one if there is one: a second press, or a second screen, sees the same attempt."""
        a = self.get(host, account)
        if a is None or not a.open:
            a = Attempt(secrets.token_urlsafe(9), host, account, self.clock())
            self._by[(host, account)] = a
        return a

    def _mine(self, host: str, account: str, attempt_id: str) -> Attempt | None:
        a = self.get(host, account)
        return a if a is not None and a.open and a.id == attempt_id else None

    def send_code(self, host: str, account: str, attempt_id: str, code: str) -> bool:
        a = self._mine(host, account, attempt_id)
        if a is None or a.state != "link" or not CODE.fullmatch(code):
            return False
        a.code, a.state, a.error = code, "checking", ""
        return True

    def cancel(self, host: str, account: str, attempt_id: str) -> None:
        """Forgotten: the supervisor no longer sees it listed, and ends what it runs."""
        if self._mine(host, account, attempt_id):
            del self._by[(host, account)]

    def listing(self, host: str) -> list[dict[str, str]]:
        """What that machine's supervisor asks for: every open attempt. A code is in it once."""
        self._sweep()
        out = []
        for a in self._by.values():
            if a.host != host or not a.open:
                continue
            item = {"id": a.id, "account": a.account, "want": "wait"}
            if a.code:
                item |= {"want": "code", "code": a.code}
                a.code = ""
            elif a.state == "starting":
                item["want"] = "start"
            out.append(item)
        return out

    def report(self, host: str, attempt_id: str, said: dict[str, Any]) -> bool:
        """What the supervisor says of one. False: no open attempt by that id there (it ends its process)."""
        self._sweep()
        a = next(
            (x for x in self._by.values() if x.host == host and x.id == attempt_id and x.open), None
        )
        state = said.get("state")
        if a is None:
            return False
        if state not in REPORTED:
            return True
        error = said.get("error")
        error = " ".join(error.split())[:200] if isinstance(error, str) else ""
        if state == "failed":
            self._end(a, "failed", error or "The sign-in did not work.")
        elif state == "done":
            a.until = _when(said.get("until"))
            a.back, a.not_back = _names(said.get("back")), _names(said.get("not_back"))
            self._end(a, "done", error)
        elif state == "link":
            # a late or repeated "link" never undoes a code that is on its way: only one that says what was wrong does
            if a.state == "starting" or (a.state == "checking" and error and not a.code):
                link = said.get("link") or a.link  # a retry without one means the same link
                if good_link(link):
                    a.state, a.link, a.error = "link", str(link), error
                else:
                    self._end(a, "failed", BAD_LINK)
        elif state != "starting":  # checking, restarting
            if state == "restarting" and a.state != state:
                a.started = self.clock()  # he is signed in: the restarts get their own time
            a.state, a.error = state, ""
        return True


def _names(v: Any) -> list[str]:
    if not isinstance(v, list):
        return []
    return [x for x in v if isinstance(x, str) and _AGENT.fullmatch(x)][:MAX_NAMES]
