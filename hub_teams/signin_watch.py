"""SIGNIN-FROM-HUB, the standing half. The usual sign-in is an EARLY one, while everything still works: a session that keeps the
old login fails days later, when that one ends. So once a minute the agents of a renewed account whose last turn failed on the
login are restarted, the same way and within the same limits as right after a sign-in.

One restart per agent per renewal. One that fails again after it is left, and Ayman is told once. A renewal made by hand in a
terminal counts too: it is seen from the login's end date, which only a sign-in moves. All of it is on disk, so a restart of
the supervisor forgets nothing.

Every restart is followed until a turn of that agent has worked. One that has none 15 minutes later (the start failed, its
session never came, it sits at a question) is said to Ayman once, by the same message."""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hub_teams import signin_restart, signins

if TYPE_CHECKING:
    from hub_teams.supervisor import TeamSupervisor

EVERY_S = 60.0
NOT_BACK_S = 15 * 60  # a restarted agent with no good turn this long is said
MOVED = timedelta(seconds=60)  # the end date later than this: someone signed in again
SAY_STILL_OUT = (
    "{agent} on {host} is still signed out after a restart with the new sign-in of the Claude account {account}. "
    "It is not restarted again: look at it on the Agents page."
)


SAY_NOT_BACK = (
    "{agent} on {host} was restarted after the new sign-in of the Claude account {account} and has not worked in the "
    "15 minutes since. Look at it on the Agents page."
)


class Ledger:
    """When each account was last renewed, and what was restarted for it. Written from more than one thread."""

    def __init__(self, file: Path, clock: Callable[[], float] = time.time):
        self.file, self.clock = file, clock
        self._lock = threading.Lock()

    def _read(self) -> dict[str, Any]:
        try:
            got = json.loads(self.file.read_text())
        except (OSError, ValueError):
            got = None
        got = got if isinstance(got, dict) else {}
        for key in ("accounts", "agents"):
            if not isinstance(got.get(key), dict):
                got[key] = {}
        return got

    def _write(self, data: dict[str, Any]) -> None:
        tmp = self.file.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        os.replace(tmp, self.file)

    def see(self, label: str, status: signins.Status | None, now: datetime | None = None) -> None:
        """What a look at the account said. A later end date, or signed in after signed out, is a renewal."""
        if status is None:
            return
        now = now or datetime.fromtimestamp(self.clock()).astimezone()
        with self._lock:
            data = self._read()
            was = data["accounts"].get(label) or {}
            new = dict(was)
            if not status.logged_in or (status.expires and status.expires <= now):
                new["out"] = True
            else:
                ends = signins._when(was.get("ends"))  # noqa: SLF001  the same record format
                moved = bool(ends and status.expires and status.expires > ends + MOVED)
                if was.get("out") or moved:
                    new["renewed"] = now.timestamp()
                new["out"] = False
                if status.expires:
                    new["ends"] = status.expires.isoformat()
            if new != was:
                data["accounts"][label] = new
                self._write(data)

    def noted(self, label: str, status: signins.Status | None) -> None:
        """A sign-in from the hub just worked: a renewal even when no earlier look is there to compare with."""
        with self._lock:
            known = bool(self._read()["accounts"].get(label, {}).get("ends"))
        self.see(label, status)
        if not known:
            with self._lock:
                data = self._read()
                data["accounts"].setdefault(label, {})["renewed"] = self.clock()
                self._write(data)

    def renewed(self) -> list[str]:
        """The accounts that have been renewed and are signed in now."""
        accounts = self._read()["accounts"]
        return sorted(k for k, v in accounts.items() if v.get("renewed") and not v.get("out"))

    def verdict(self, agent: str, label: str, failed_at: float) -> str:
        """For one whose last turn failed on the login: "go" (restart it), "wait" (restarted, no turn of it since), or "again"
        (it failed after its restart)."""
        data = self._read()
        renewed = (data["accounts"].get(label) or {}).get("renewed")
        done = data["agents"].get(agent) or {}
        if not renewed:
            return "wait"  # nothing says there is a newer login to give it
        if done.get("renewed") != renewed:
            return "go"
        return "again" if failed_at > float(done.get("at") or 0) else "wait"

    def did(self, agent: str, label: str, team: str = "") -> None:
        with self._lock:
            data = self._read()
            renewed = (data["accounts"].get(label) or {}).get("renewed")
            data["agents"][agent] = {"renewed": renewed, "at": self.clock(), "label": label, "team": team}  # fmt: skip
            self._write(data)

    def unproven(self) -> dict[str, dict[str, Any]]:
        """The restarts with no good turn seen yet, and nothing said about them."""
        agents = self._read()["agents"]
        return {k: v for k, v in agents.items() if v.get("at") and not (v.get("ok") or v.get("told"))}  # fmt: skip

    def close(self, agent: str) -> None:
        """Nothing more to follow: a turn of it worked, or none is to be expected."""
        with self._lock:
            data = self._read()
            data["agents"].setdefault(agent, {})["ok"] = True
            self._write(data)

    def untold(self, agent: str) -> bool:
        return not (self._read()["agents"].get(agent) or {}).get("told")

    def told(self, agent: str) -> None:
        with self._lock:
            data = self._read()
            data["agents"].setdefault(agent, {})["told"] = True
            self._write(data)


class Watch:
    def __init__(self, base: Path, clock: Callable[[], float] = time.time):
        self.ledger = Ledger(base / "signin_renewals.json", clock)
        self.clock = clock
        self._last = 0.0
        self._pending: list[signin_restart.Later] = []

    def may(self, sup: TeamSupervisor, agent: str, label: str, failed_at: float) -> str:
        """`verdict`, and the one message about an agent that a restart did not help."""
        verdict = self.ledger.verdict(agent, label, failed_at)
        if verdict == "again" and self.ledger.untold(agent):
            self._tell(sup, agent, label, SAY_STILL_OUT)
        return verdict

    def _tell(self, sup: TeamSupervisor, agent: str, label: str, words: str) -> None:
        name = sup.account_names.get(label) or repr(label)
        line = words.format(agent=agent, host=sup.host, account=name)
        try:
            sup.api.send_dm("ayman", line, {"kind": "claude_signin", "host": sup.host, "account": label, "agent": agent})  # fmt: skip
        except Exception as e:  # noqa: BLE001  said at the next look
            sup.log("signin_notice_failed", member=agent, error=type(e).__name__)
        else:
            self.ledger.told(agent)

    def _follow(self, sup: TeamSupervisor) -> None:
        for agent, done in self.ledger.unproven().items():
            try:
                if not signin_restart.still_here(sup, agent, done.get("team")):
                    self.ledger.close(agent)
                    sup.log("signin_follow_closed", member=agent)
                    continue
                turn = signin_restart.worked_since(sup, agent, str(done.get("team") or ""), float(done["at"]))  # fmt: skip
            except Exception as e:  # noqa: BLE001  one must not cost the others theirs
                sup.log("signin_follow_failed", member=agent, error=type(e).__name__)
                continue
            if turn is True:
                self.ledger.close(agent)
            elif turn is False and self.clock() - float(done["at"]) > NOT_BACK_S:
                self._tell(sup, agent, str(done.get("label") or ""), SAY_NOT_BACK)

    def step(self, sup: TeamSupervisor, run: Callable[..., Any] = subprocess.run) -> None:
        """On the supervisor's main loop, which alone starts and stops agents."""
        self._pending = [later for later in self._pending if later() is None]
        now = self.clock()
        if now - self._last < EVERY_S:
            return
        self._last = now
        self._follow(sup)
        for label in self.ledger.renewed():
            _, _, later = signin_restart.restart(sup, label, run)
            if later is not None:
                self._pending.append(later)
