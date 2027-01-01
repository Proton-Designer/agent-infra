"""THE PUBLIC DOOR, looked at from outside (phase 8). Every 5 minutes: the public address without a token. The name leads to
Tailscale's public relay, also from the Mini itself; the right answer is 401. When three in a row are wrong, the place is looked for:
the internet, then tailscaled, then the public app on the Mini, then what is published.

Looking and telling are on. What acts on tailscaled (TERM, then KILL) is PRACTICE unless HUB_KEEPER_ON names `tailscaled`: one
line "would restart". Never while somebody is connected to 22 or 5900 through it, nor within an hour of the last time. Nothing is
ever published, changed or unpublished in Tailscale from here: a lost setting is told with the one command.

`judge` is the whole judgement: memory of the last looks and a `Look` that answers only what is asked -> the new memory and what to
do. Standard library only, and no syntax newer than Python 3.9: the keeper runs it."""

from __future__ import annotations

import copy
import json
import os
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

LABEL = "com.agent-infra.tailscaled"
NAME = "tailscaled"  # as HUB_KEEPER_ON names it
EVERY_S = 300
BAD = 3  # so many wrong answers in a row count
AGAIN_S = 3600  # between two restarts
PER_DAY = 4  # then no more that day: it is told by the hour's rule
LONG_S = 3600  # cut off so long is said, whatever the reason
KILL_AFTER_S = 45
LIMIT_S = 5.0
CHECK_LIMIT_S = 10.0
LOOK_S = 25.0  # all the looks of one run together: the keeper's run ends itself at 45 s, and the services' looks come first
FORWARDED = ("22", "5900")  # the ways into the Mini that go through tailscaled
INTERNET = "https://one.one.one.one/ https://www.apple.com/library/test/success.html"

OPEN_TEXT = (
    "The public address of the hub answers WITHOUT a sign-in. Something is open that must not be. Look now: "
    "scripts/tailscale-expose.sh check (to close it: scripts/tailscale-expose.sh off)."
)
GONE_TEXT = (
    "The public address of the hub is no longer published: cloud agents cannot reach it. I publish nothing myself. The command: "
    "scripts/tailscale-expose.sh apply"
)
WRONG_TEXT = "Tailscale publishes something on the Mini that it should not. I change nothing. Look: scripts/tailscale-expose.sh check"
SIGNED_OUT_TEXT = "Tailscale on the Mini is signed out or stopped: cloud agents cannot reach the hub. Sign in with: ts up"
SHUT_TEXT = (
    "Cloud agents cannot reach the hub from outside although everything on the Mini answers. I restarted tailscaled once and the "
    "door is still shut."
)
LONG_TEXT = "Cloud agents have not been able to reach the hub from outside for over an hour. Found: {found}."


class Late(Exception):
    """The run's time for the door is used up: what was not looked at is not known, and nothing is done about it."""


_NONE = object()


def _within(seconds: float, ask: Callable[[], Any]) -> Any:
    """What `ask` returns, or _NONE when it does not come back: a name lookup has no time limit of its own, and a program that
    was killed can leave one behind that still holds its output. What is left behind dies with the keeper's run."""
    got: list = []
    thread = threading.Thread(target=lambda: got.append(ask()), daemon=True)
    thread.start()
    thread.join(seconds)
    return got[0] if got else _NONE


def _check_script(data: str) -> str:
    """The check of what is published, of the release that runs. The keeper itself runs from <data>/run/keeper.good, where no
    scripts are."""
    deploy = os.environ.get("AGENT_INFRA_DEPLOY") or (data and os.path.join(data, "deploy"))
    for root in (deploy, os.path.dirname(os.path.dirname(os.path.abspath(__file__)))):
        path = os.path.join(root, "scripts", "tailscale-expose.sh") if root else ""
        if os.path.isfile(path):
            return path
    return ""


class Look:
    """The looks, each one asked only when the judgement needs it. The environment names other addresses (drill, tests)."""

    def __init__(self, base: str, pid: int = 0, data: str = "") -> None:
        self.base, self.pid, self.data = base.rstrip("/"), pid, data
        self.until = 0.0  # set by the first look

    def _ask(self, ask: Callable[[], Any], limit: float, otherwise: Any) -> Any:
        """One look within its own limit (`otherwise` when it does not come back) and within the run's limit for all of them."""
        self.until = self.until or time.monotonic() + LOOK_S
        left = self.until - time.monotonic()
        if left <= 0:
            raise Late
        got = _within(min(limit, left), ask)
        if got is not _NONE:
            return got
        if left < limit:
            raise Late
        return otherwise

    def status(self) -> int:
        """The public address, without a token and without following a redirect. 0 = nothing came back."""
        url = self.base + "/mcp"
        return self._ask(lambda: _get(url), LIMIT_S, 0)

    def internet(self) -> bool:
        urls = (os.environ.get("DOOR_INTERNET") or INTERNET).split()
        return any(self._ask(lambda u=url: _get(u), LIMIT_S, 0) for url in urls)

    def daemon(self) -> str:
        """ "ok", "silent" (it does not answer its own client), "stopped" (signed out or down), "" = cannot tell."""
        return self._ask(self._daemon, LIMIT_S + 1, "silent")

    def _daemon(self) -> str:
        cli = os.environ.get("TAILSCALE_BIN") or os.path.expanduser("~/.local/bin/ts")
        if not os.access(cli, os.X_OK):
            return ""
        try:
            got = subprocess.run(  # noqa: S603
                [cli, "status", "--json"], capture_output=True, text=True, timeout=LIMIT_S
            )
        except subprocess.TimeoutExpired:
            return "silent"
        except (OSError, subprocess.SubprocessError):
            return ""
        if got.returncode != 0:
            return "silent"
        try:
            state = json.loads(got.stdout).get("BackendState")
        except (ValueError, AttributeError):
            return ""
        return "ok" if state in (None, "Running") else "stopped"

    def local(self) -> bool:
        """The public app on the Mini itself: any answer."""
        port = os.environ.get("HUB_PUBLIC_PORT") or "8720"
        url = os.environ.get("DOOR_LOCAL") or f"http://127.0.0.1:{port}/mcp"
        return self._ask(lambda: _get(url), LIMIT_S, 0) != 0

    def published(self) -> str:
        """ "ok", "gone" (nothing is funnelled), "wrong" (more than the public app is), "" = cannot tell."""
        return self._ask(self._published, CHECK_LIMIT_S + 1, "")

    def _published(self) -> str:
        script = os.environ.get("DOOR_EXPOSE") or _check_script(self.data)
        if not script:
            return ""
        try:
            got = subprocess.run(  # noqa: S603
                [script, "check", "--require"],
                capture_output=True,
                text=True,
                timeout=CHECK_LIMIT_S,
            )
        except (OSError, subprocess.SubprocessError):
            return ""
        if (
            got.returncode == 1
        ):  # it ends with 1 also when it could not look: only its FAIL lines mean what it says
            return "wrong" if "FAIL" in got.stdout + got.stderr else ""
        return {0: "ok", 3: "gone"}.get(got.returncode, "")

    def connected(self) -> bool:
        """Somebody is on 22 or 5900 through tailscaled. It cannot be told = somebody is."""
        return self._ask(self._connected, LIMIT_S + 1, True)

    def _connected(self) -> bool:
        if self.pid <= 1:
            return False  # no process: nobody is connected through it
        command = os.environ.get("DOOR_LSOF") or "/usr/sbin/lsof"
        try:
            got = subprocess.run(  # noqa: S603
                [command, "-nP", "-a", "-p", str(self.pid), "-iTCP", "-sTCP:ESTABLISHED"],
                capture_output=True,
                text=True,
                timeout=LIMIT_S,
            )
        except (OSError, subprocess.SubprocessError):
            return True
        if got.returncode != 0 and (got.returncode != 1 or got.stderr.strip()):
            return True  # 1 with nothing said is lsof's "nothing found"
        for line in got.stdout.splitlines():
            far = line.partition("->")[2].split(" ")[0]
            if far.rpartition(":")[2] in FORWARDED:
                return True
        return False


class _Stay(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a: Any, **k: Any) -> None:
        return None


def _get(url: str) -> int:
    """The status of the answer, 0 = none. No proxy, no redirect, nothing in the request but the address."""
    if not url.startswith(("https://", "http://127.0.0.1")):
        return 0
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _Stay())
    opener.addheaders = [("User-Agent", "door-check")]
    try:
        with opener.open(url, timeout=LIMIT_S) as got:  # noqa: S310
            return int(got.status)
    except urllib.error.HTTPError as e:
        return int(e.code)
    except Exception:  # noqa: BLE001  whatever went wrong, nothing came back
        return 0


@dataclass
class Verdict:
    memory: dict
    step: str = ""  # "term" or "kill", only when it may act
    say: str | None = None  # None = as it is, "" = taken back, else the sentence
    notes: list = field(default_factory=list)  # {service, what, did, held}


def fresh() -> dict:
    return {
        "probed": 0.0,
        "looking": False,  # written before a look: still there = that run was ended in the middle of it
        "bad": 0,
        "since": 0.0,  # the first wrong answer of this time
        "told": "",  # what has been said of it
        "noted": "",  # the last line written, so that it is written once
        "restarts": [],  # when (also the ones practice only wrote down)
        "tried": False,  # a restart was made or written down for this time
        "real": False,  # and it was made: practice only wrote it down
        "term": 0.0,  # a TERM that is under way
        "pid": 0,  # and to which process
    }


def _memory(got: Any, now: float) -> dict:
    new = fresh()
    if not isinstance(got, dict):
        return new
    for key, value in new.items():
        kept = got.get(key, value)
        if isinstance(value, list):
            if isinstance(kept, list):
                new[key] = [t for t in kept if isinstance(t, (int, float)) and 0 <= now - t < 86400]
        elif isinstance(value, float):
            if isinstance(kept, (int, float)) and 0 <= kept <= now:
                new[key] = float(kept)
        elif type(kept) is type(value):
            new[key] = kept
    return new


def _line(out: Verdict, what: str, did: str, held: Any = None) -> None:
    if out.memory["noted"] == what + did:
        return
    out.memory["noted"] = what + did
    out.notes.append({"service": "door", "what": what, "did": did, "held": held})


def _tell(out: Verdict, kind: str, text: str) -> None:
    if out.memory["told"] != kind:
        out.memory["told"] = kind
        out.say = text


def judge(
    memory: Any,
    look: Any,
    now: float,
    may_act: bool,
    quiet: str = "",
    every: float = EVERY_S,
    begin: Callable[[dict], None] | None = None,
    busy: bool = False,
) -> Verdict:
    """`may_act`: HUB_KEEPER_ON names tailscaled. `busy`: the keeper has taken another step in this run; then no step is taken and
    none is written down, and what is due stays due. `begin` writes the memory down before a look."""
    out = Verdict(_memory(copy.deepcopy(memory), now))
    m = out.memory
    if quiet:  # a deploy, a pause, a Mini that has just started: nothing is judged, and the count starts again
        m.update(bad=0, term=0.0, looking=False)
        return out
    if m["looking"]:  # that look had no answer
        m.update(looking=False, bad=m["bad"] + 1, since=m["since"] or m["probed"])
    if m["term"]:
        if look.pid != m["pid"] or not may_act:
            m["term"] = 0.0
        elif now - m["term"] >= KILL_AFTER_S:
            if not busy:  # else the KILL stays due
                m["term"] = 0.0
                out.step = "kill"
                _line(out, "tailscaled did not stop when asked", "kill")
            return out
    if m["probed"] and now - m["probed"] < every:
        return out
    m.update(probed=now, looking=True)
    if begin:
        begin(dict(m))
    try:
        _looked(out, look, now, may_act, busy)
    except Late:
        pass
    m["looking"] = False
    return out


def _looked(out: Verdict, look: Any, now: float, may_act: bool, busy: bool) -> None:
    m = out.memory
    status = look.status()
    if status == 401:
        if m["bad"] >= BAD or m["told"]:
            _line(out, "the public door answers again", "", True)
            out.say = ""
        m.update(bad=0, since=0.0, told="", noted="", tried=False, real=False, term=0.0)
        return
    if status == 200:  # no counting here: open is open
        _line(out, "the public door answers without a sign-in", "said so")
        _tell(out, "open", OPEN_TEXT)
        return
    m["bad"] += 1
    m["since"] = m["since"] or now
    if m["bad"] >= BAD:
        found = _find(out, look, now, may_act, busy)
        if found and not m["told"] and now - m["since"] >= LONG_S:
            _tell(out, "long", LONG_TEXT.format(found=found))


def _find(out: Verdict, look: Any, now: float, may_act: bool, busy: bool) -> str:
    """Where it hangs; what is to be done there. Returns the finding in words."""
    m = out.memory
    if not look.internet():
        _line(out, "the public door is shut and there is no internet", "nothing")
        return "no internet"
    daemon = look.daemon()
    if daemon == "stopped":
        _line(out, "tailscaled is signed out or stopped", "said so")
        _tell(out, "signed out", SIGNED_OUT_TEXT)
        return "tailscaled signed out"
    if daemon != "silent":
        if not look.local():
            _line(out, "the public door is shut: the hub's public app does not answer", "nothing")
            return "the public app on the Mini does not answer"  # the hub's case: the keeper's own entry for it
        published = look.published()
        if published in ("gone", "wrong"):
            _line(out, f"the public door is shut: what is published is {published}", "said so")
            _tell(out, published, GONE_TEXT if published == "gone" else WRONG_TEXT)
            return f"the published setting is {published}"
    what = (
        "tailscaled does not answer"
        if daemon == "silent"
        else "the public door is shut although everything behind it answers"
    )
    # all well behind the door: one restart, then it is said. One that practice only wrote down is not one, once the switch is on
    if daemon != "silent" and m["tried"] and (m["real"] or not may_act):
        if may_act:  # in practice nothing was restarted: the hour's rule says it
            _tell(out, "shut", SHUT_TEXT)
        return what
    if look.connected():
        _line(out, what, "would wait: somebody is connected through it")
        return what
    if m["restarts"] and now - m["restarts"][-1] < AGAIN_S:
        return what
    if len(m["restarts"]) >= PER_DAY:
        return what
    if busy:  # the next run looks again, not in five minutes
        m["probed"] = 0.0
        return what
    m["restarts"].append(now)
    m.update(tried=True, real=may_act)
    if not may_act:
        _line(out, what, "would restart it")
        return what
    out.step = "term"
    m.update(term=now, pid=look.pid)
    _line(out, what, "term")
    return what
