"""SIGNIN-FROM-HUB, the host's half: Ayman taps "Sign in again" in the hub; this machine starts `claude auth login` for that
account in a hidden terminal, hands the link to the hub, types in the code he pastes there, and says how it went.

States posted: link (again, with `error`, for a code that is not whole) -> checking -> restarting -> done, or failed. The
attempt lives in this object only: no file, no log line and no message ever holds the link, the code or what the terminal
printed, and `error` is always a sentence of ours. Success is what `claude auth status` says afterwards, not what was printed."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from hub_teams import accounts, signin_term, signins
from hub_teams.api import ApiError

LIMIT_S = 600.0  # one attempt
NO_LINK_S = 60.0
GIVE_UP_S = 720.0  # a result the hub never took is dropped
OPEN_POLL_S, IDLE_POLL_S = 2.0, 5.0
REPORT_S = 300.0  # how old the account list in the health report may be
MAX_ACCOUNTS = 8
LINK_HOSTS = ("claude.ai", "claude.com")
PROMPT = "Paste code here"
NOT_WHOLE = "look like the full code"
REFUSED = "wasn't accepted"
FINAL = ("done", "failed")

SAY_NOT_WHOLE = "That is not the whole code. Copy all of it, including the # in the middle."
SAY_REFUSED = "Claude did not accept that code. It may be old or already used. Start again."
SAY_ENDED = "Claude's sign-in stopped before it finished. Start again."
SAY_NO_LINK = "Claude showed no sign-in link. Start again."
SAY_BAD_LINK = "The sign-in link was not Claude's own, so it is not shown."
SAY_LATE = "It took more than 10 minutes. Start again."
SAY_UNCHANGED = "Claude says nothing changed: the sign-in ends when it did before."
SAY_OTHER = (
    "You signed in as a different account, so this one is now signed in as that. "
    "Sign in again with the right account."
)
SAY_UNSURE = "The Mac could not check whether the sign-in worked. Look at the account in a minute."
SAY_NO_START = "The Mac could not start Claude's sign-in."
SAY_BUSY = "A sign-in for this account is already open."
SAY_UNKNOWN = "This Mac does not know that account."
SAY_RESTARTED = "The Mac restarted while you were signing in. Start again."
SAY_NO_RESTART = "Signed in, but the Mac could not restart the agents. Look at Agents."

Look = tuple[signins.Status | None, tuple[str, str] | None]


def link_in(text: str) -> str | None:
    """The first web address printed; "" when it is not Claude's own over https."""
    found = re.search(r"https?://[^\s\x00-\x1f\x7f]+", text)
    if not found:
        return None
    url = urlsplit(found[0])
    ok = url.scheme == "https" and url.netloc in LINK_HOSTS
    return found[0] if ok else ""


@dataclass
class Attempt:
    id: str
    label: str
    began: float
    term: signin_term.Terminal | None = None
    state: str = "starting"
    typed: bool = False  # a code is in: from here the command is left to finish
    before: Look = (None, None)
    link: str = ""  # said again with every "paste it again": the hub shows no field without one
    until: str | None = None
    # (back, not back, error), once the agents were seen to: set by the main loop, posted by this object's own thread
    restarted: tuple[list[str], list[str], str] | None = None
    waiting: tuple[list[str], list[str], Callable[[], Any]] | None = (
        None  # an agent still to be seen
    )
    outbox: dict[str, Any] | None = None  # said, not yet taken by the hub
    gone: bool = False  # the hub has forgotten it


class Flow:
    def __init__(
        self,
        host: str,
        api: Any,
        base: Path,
        claude: Callable[[], str] = lambda: "claude",
        names: Callable[[], dict[str, str]] = dict,
        log: Callable[..., None] = lambda *a, **kw: None,
        clock: Callable[[], float] = time.monotonic,
        look: Callable[[str, str], Look] = signins.look,
        renewed: Callable[[str, signins.Status | None], None] = lambda label, status: None,
    ):
        self.renewed = renewed
        self.host, self.api, self.base = host, api, base
        self.claude, self.names, self.log, self.clock, self.look = claude, names, log, clock, look
        self.open: dict[str, Attempt] = {}
        self.closed: list[str] = []
        self._report: tuple[float, list[dict[str, Any]]] | None = None
        self._poll_error = ""

    # ------------------------------------------------------------------ the loop
    def run(self, sleep: Callable[[float], None] = time.sleep) -> None:
        while True:
            try:
                self.step()
            except Exception as e:  # noqa: BLE001  the supervisor's other work goes on
                self.log("signin_step_failed", error=type(e).__name__)
            sleep(OPEN_POLL_S if self.open else IDLE_POLL_S)

    def step(self) -> None:
        wanted = self._wanted()
        if wanted is not None:
            self._reconcile(wanted)
        for a in list(self.open.values()):
            self._advance(a)

    def close(self) -> None:
        for a in list(self.open.values()):
            self._drop(a)

    def _wanted(self) -> list[dict[str, Any]] | None:
        """None = the hub could not be asked: what is open goes on."""
        ask = getattr(self.api, "signins", None)
        if ask is None:
            return None
        try:
            got = ask(self.host)
        except Exception as e:  # noqa: BLE001  asked again shortly; said once
            if str(e) != self._poll_error and not (isinstance(e, ApiError) and e.status == 404):
                self.log("signin_poll_failed", error=type(e).__name__)
            self._poll_error = str(e)
            return None
        self._poll_error = ""
        return got

    def _reconcile(self, wanted: list[dict[str, Any]]) -> None:
        # what the hub no longer lists goes FIRST: a cancelled one must not make the next one "already open"
        listed = {str(item.get("id") or "") for item in wanted}
        for a in list(self.open.values()):
            if a.id in listed or a.state in FINAL:
                continue
            if a.typed:
                a.gone = True  # it may be writing the new login this moment
            else:
                self._drop(a)
        for item in wanted:
            aid, label, want = (str(item.get(k) or "") for k in ("id", "account", "want"))
            if not aid or aid in self.closed:
                continue
            a = self.open.get(aid)
            if a is None:
                if want == "start":
                    self._open(aid, label)
                    continue
                a = self.open[aid] = Attempt(aid, label, self.clock())
                if want == "cancel":
                    self._drop(a)
                else:
                    self._fail(a, SAY_RESTARTED)
            elif want == "cancel" and not a.typed and a.state not in FINAL:
                self._drop(a)
            elif want == "code" and a.state == "link" and isinstance(item.get("code"), str):
                self._type(a, item["code"])

    def _open(self, aid: str, label: str) -> None:
        busy = any(x.label == label and x.state not in FINAL for x in self.open.values())
        a = self.open[aid] = Attempt(aid, label, self.clock())
        if not accounts.LABEL.fullmatch(label) or label not in signins.offered(self._record()):
            return self._fail(a, SAY_UNKNOWN)
        if busy:
            return self._fail(a, SAY_BUSY)
        try:
            a.before = self.look(label, self.claude())
            quiet = signin_term.no_browser(self.base)
            env = signins.environment(label)
            env.update(
                BROWSER=str(quiet / "open"),
                PATH=f"{quiet}:{env.get('PATH', '/usr/bin:/bin')}",
                TERM="dumb",
            )
            a.term = signin_term.Terminal(
                [self.claude(), "auth", "login", "--claudeai"], env, Path.home()
            )
        except OSError as e:
            self.log("signin_start_failed", account=label, error=type(e).__name__)
            return self._fail(a, SAY_NO_START)
        self.log("signin_started", account=label)

    def _type(self, a: Attempt, code: str) -> None:
        code = code.strip()
        # only what a code is made of: a control character typed into a terminal is a command to it
        if not a.term or not re.fullmatch(r"[!-~]{1,600}", code):
            return self._say(a, "link", link=a.link, error=SAY_NOT_WHOLE)
        a.term.forget()
        a.term.send(code)
        time.sleep(0.3)  # the command takes a pasted line and its Enter apart
        a.term.send("\r")
        a.typed, a.state = True, "checking"
        self._say(a, "checking")

    def _advance(self, a: Attempt) -> None:
        self._flush(a)
        if a.id not in self.open:
            return
        age = self.clock() - a.began
        if a.state in FINAL:
            if a.outbox is None or a.gone or age > GIVE_UP_S:
                self._drop(a)
            return
        if a.state == "restarting":
            if a.restarted is not None:
                self._done(a, *a.restarted)
            return
        if a.term is None:
            return
        ended = a.term.code()  # before the read: nothing printed before the end is then missed
        text = a.term.read().replace("’", "'")
        if age > LIMIT_S:
            self._fail(a, SAY_LATE)
        elif a.state == "starting":
            link = link_in(text) if PROMPT in text else None
            if link:
                a.term.forget()
                a.state, a.link = "link", link
                self._say(a, "link", link=link)
            elif link == "":
                self._fail(a, SAY_BAD_LINK)
            elif ended is not None:
                self._fail(a, SAY_ENDED)
            elif age > NO_LINK_S:
                self._fail(a, SAY_NO_LINK)
        elif ended is not None:
            self._judge(a, ended, text)
        elif a.state == "checking" and NOT_WHOLE in text:
            a.term.forget()
            a.state, a.typed = "link", False
            self._say(a, "link", link=a.link, error=SAY_NOT_WHOLE)

    def _judge(self, a: Attempt, ended: int, text: str) -> None:
        """The command is over: what the folder says now decides."""
        after, who = self.look(a.label, self.claude())
        before, was = a.before
        self._report = None
        if was and who and was != who:
            return self._fail(a, SAY_OTHER)
        renewed = bool(after and after.logged_in) and (
            ended == 0
            # nothing to compare the end date with: then the command itself must have succeeded
            if before is None or (before.logged_in and before.expires is None)
            else not before.logged_in
            or bool(after and after.expires and before.expires and after.expires > before.expires)
        )
        if renewed:
            a.until = after.expires.isoformat() if after and after.expires else None
            # recorded BEFORE the main loop can see "restarting", or it finds no renewal and restarts nothing
            self.renewed(a.label, after)
            a.state = "restarting"
            self.log("signin_done", account=a.label)
            return self._say(a, "restarting", until=a.until)
        if REFUSED in text:
            return self._fail(a, SAY_REFUSED)
        if after is None:
            return self._fail(a, SAY_UNSURE)
        self._fail(a, SAY_UNCHANGED if ended == 0 else SAY_ENDED)

    def run_restarts(self, restart: Callable[[str], tuple[list[str], list[str], Any]]) -> None:
        """Called on the supervisor's main loop, which alone starts and stops agents. `restart` gives who is back, who is not,
        and (for an agent that takes a while to be seen) a look to repeat until it answers: (back, not back, sentence)."""
        for a in list(self.open.values()):
            if a.state != "restarting" or a.restarted is not None:
                continue
            try:
                if a.waiting is None:
                    a.waiting = restart(a.label)
                back, not_back, later = a.waiting
                more: tuple[list[str], list[str], str] | None = ([], [], "")
                if later is not None:
                    more = later()
                if more is not None:
                    a.restarted = (back + more[0], not_back + more[1], more[2])
            except Exception as e:  # noqa: BLE001  signed in all the same: say so
                self.log("signin_restart_failed", account=a.label, error=type(e).__name__)
                a.restarted = ([], [], SAY_NO_RESTART)

    # ------------------------------------------------------------------ saying it
    def _done(self, a: Attempt, back: list[str], not_back: list[str], error: str = "") -> None:
        a.state = "done"
        extra = {"error": error} if error else {}
        self._say(a, "done", until=a.until, back=back, not_back=not_back, **extra)
        self.log("signin_agents", account=a.label, back=len(back), not_back=len(not_back))

    def _fail(self, a: Attempt, why: str) -> None:
        if a.term:
            a.term.end()
        a.state = "failed"
        self.log("signin_failed", account=a.label, why=why)
        self._say(a, "failed", error=why)

    def _say(self, a: Attempt, state: str, **extra: Any) -> None:
        a.outbox = {"state": state, **{k: v for k, v in extra.items() if v is not None}}
        self._flush(a)

    def _flush(self, a: Attempt) -> None:
        if a.outbox is None or a.gone:
            return
        try:
            self.api.signin_state(self.host, a.id, a.outbox)
        except ApiError as e:
            if e.status != 404:
                return  # kept, and said again at the next step
            a.gone = True
            if not a.typed:
                self._drop(a)
        except Exception:  # noqa: BLE001  the hub is away: kept
            return
        a.outbox = None

    def _drop(self, a: Attempt) -> None:
        if a.term:
            a.term.end()
        if self.open.pop(a.id, None) is not None:
            self.closed = [*self.closed[-50:], a.id]

    # ------------------------------------------------------------------ for the health report
    def _record(self) -> dict[str, Any]:
        try:
            got = json.loads((self.base / "signin_alert.json").read_text())
        except (OSError, ValueError):
            return {}
        return got if isinstance(got, dict) else {}

    def forget(self) -> None:
        """The next report looks again."""
        self._report = None

    def report(self) -> list[dict[str, Any]]:
        """Each account this machine can read: its label, Ayman's name for it, signed in or not, and the two dates. Nothing
        that says whose it is."""
        now = self.clock()
        if self._report and now - self._report[0] < REPORT_S:
            return self._report[1]
        out: list[dict[str, Any]] = []
        for label in signins.offered(self._record()):
            status = signins.read(label, self.claude())
            if status is None:
                continue
            last = status.expires.astimezone(UTC) if status.expires else None
            first: datetime | None = last - signins.WINDOW if last else None
            out.append(
                {
                    "account": label,
                    "name": self.names().get(label, ""),
                    "signed_in": status.logged_in and not (last and last <= datetime.now(UTC)),
                    "first_end": first.isoformat() if first else None,
                    "last_end": last.isoformat() if last else None,
                }
            )
        self._report = (now, out[:MAX_ACCOUNTS])
        return self._report[1]
