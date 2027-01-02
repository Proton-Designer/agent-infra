"""AWAY: a test that waits on one machine may be run by another (hub_teams/jobs.py says when, hub_teams/away.py carries it).

The hub is the letter box between two supervisors, which both only ever call the hub: no port, no key, no address between them.
Offers and results live in this process only, for minutes: a restart forgets them, and the job then runs where it waits. The hub
chooses nothing and passes on no command: a repository's name, a commit and test names, which the other machine checks again and
builds its own command from."""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from hub.teams import common as cm

MAX_OFFERS = 20  # of one machine
OFFER_S = 30.0  # an offer its machine no longer repeats is taken back
TAKER_S = 45.0  # a machine silent for this long is gone, whatever it was running
TAIL_MAX = 8000
_ID = re.compile(r"[0-9a-f]{32}")
_REPO = re.compile(r"[\w.-]{1,100}/[\w.-]{1,100}")
_COMMIT = re.compile(r"[0-9a-f]{40}")


@dataclass
class Offer:
    id: str
    origin: str
    machine: str
    job: dict[str, Any]
    seen: float
    state: str = "offered"  # offered | running | done | lost
    beat: float = 0.0
    result: dict[str, Any] | None = None


def _offer(v: Any, origin: str, now: float) -> Offer | None:
    if not isinstance(v, dict):
        return None
    ident, machine, args = v.get("id"), v.get("machine"), v.get("args")
    repo, commit = v.get("repo"), v.get("commit")
    if not (isinstance(ident, str) and _ID.fullmatch(ident)):
        return None
    if not (isinstance(machine, str) and cm.HOST.match(machine)) or machine == origin:
        return None
    if not (isinstance(repo, str) and _REPO.fullmatch(repo)):
        return None
    if not (isinstance(commit, str) and _COMMIT.fullmatch(commit)):
        return None
    if not isinstance(args, list) or not 0 < len(args) <= 60:
        return None
    if not all(isinstance(a, str) and 0 < len(a) <= 300 for a in args):
        return None
    return Offer(ident, origin, machine, {"id": ident, "repo": repo, "commit": commit, "args": args}, now)  # fmt: skip


def _result(v: dict[str, Any]) -> dict[str, Any]:
    rc, ran, tail, why = v.get("rc"), v.get("ran_s"), v.get("tail"), v.get("why")
    return {
        "rc": rc if type(rc) is int else -1,  # only a real 0 is green
        "ran_s": round(float(ran), 1) if isinstance(ran, int | float) and 0 <= ran < 86400 else 0,
        "tail": tail[-TAIL_MAX:] if isinstance(tail, str) else "",
        "why": why[:200] if isinstance(why, str) else "",
    }


class AwayJobs:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self.offers: dict[str, Offer] = {}

    def offer(self, origin: str, offers: list[Any]) -> dict[str, dict[str, Any]]:
        """All that waits on `origin` now: what is not in the list any more is taken back. The answer says how each stands."""
        now = self.clock()
        self._drop_old(now)
        said = [o for v in offers[:MAX_OFFERS] if (o := _offer(v, origin, now))]
        names = {o.id for o in said}
        self.offers = {k: o for k, o in self.offers.items() if o.origin != origin or k in names}
        for o in said:
            known = self.offers.setdefault(o.id, o)
            if known.origin == origin:
                known.seen = now
        return {
            o.id: {"state": o.state, **(o.result or {})}
            for o in self.offers.values()
            if o.origin == origin
        }

    def take(self, machine: str, running: Any, done: Any, ready: bool) -> dict[str, Any]:
        """What `machine` runs, finished, or has room for. The answer: `stop` when nobody waits for its job any more, or a `job`."""
        now = self.clock()
        self._drop_old(now)
        if isinstance(done, dict):
            o = self.offers.get(str(done.get("id")))
            if o and o.machine == machine and o.state != "done":
                o.state, o.result = "done", _result(done)
        mine = [o for o in self.offers.values() if o.machine == machine]
        for o in mine:
            # a machine that lost its job does not get it twice; one that still has it after a restart of the hub keeps it
            if o.state in ("running", "lost") or (o.state == "offered" and o.id == running):
                o.state, o.beat = ("running", now) if o.id == running else ("lost", o.beat)
        if running:
            return {"stop": not any(o.id == running and o.state == "running" for o in mine)}
        waiting = [o for o in mine if o.state == "offered"] if ready else []
        if not waiting:
            return {}
        o = waiting[0]  # first offered, first run
        o.state, o.beat = "running", now
        return {"job": o.job}

    def _drop_old(self, now: float) -> None:
        self.offers = {k: o for k, o in self.offers.items() if now - o.seen <= OFFER_S}
        for o in self.offers.values():
            if o.state == "running" and now - o.beat > TAKER_S:
                o.state = "lost"
