"""RM-3 switched on: which ONE member is started again now, in its own conversation, because its session has grown.

`refresh.py` looks and writes the practice log. This decides, in the team supervisor, which then uses the restart queue a lead's
own `member_restart` uses. Nothing here is on by itself: `control.on_for` asks for both Agent Hub leads (for this very code) and
the team's own lead. A member is taken only when ALL of this holds, asked now and not read from a log:
  * it is no lead, no Jarvis, no librarian, and its team is one this host runs (an adopted team's own are only watched);
  * its claude holds refresh.SESSION_BYTES;
  * nothing on this machine holds it (`refresh.held`: a turn, typed text, a question, a command, a job, a timer, 15 quiet minutes);
  * its hand-over is written: RESUME_PLAN is no more than HANDOFF_S older than the last word of its conversation;
  * the hub knows of nothing (an unread message, an open question, a card it works on, a verdict it owes), and answers;
  * no release runs, no pause, no other member was started again in the last GAP_S on this host, and not this one today.
Two minutes later the supervisor looks whether it came back in the same conversation and writes what was really freed. One that
did not takes its team off the list, and the team's lead is told."""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any

from hub_teams.resources import refresh, store

STATE = "renewed.json"
LOOK_S = 60.0
GAP_S = 600.0  # one at a time: the last one has settled and been looked at
AGAIN_S = 86400.0
HANDOFF_S = 600.0  # the plan is written inside the last turn, so it is always a little older than that turn's last word
SEEN_S = 120.0  # a resumed conversation has its size again by then
GONE_S = 600.0  # and by then it is back, or it is not coming back
NEVER = ("jarvis", "librarian")


def load(folder: Path) -> dict[str, Any]:
    """{"last": when the last one was taken, "members": {agent: when}, "open": the one still to be looked at}"""
    try:
        d = json.loads((folder / STATE).read_text())
    except FileNotFoundError:
        d = {}
    except (OSError, ValueError):
        d = None
    if not isinstance(d, dict):
        return {"last": float("inf"), "members": {}, "open": None}  # cannot tell who had its turn: nobody  # fmt: skip
    members = d.get("members")
    return {"last": float(d.get("last") or 0), "members": members if isinstance(members, dict) else {}, "open": d.get("open")}  # fmt: skip


def save(folder: Path, d: dict[str, Any]) -> None:
    tmp = folder / f"{STATE}.{os.getpid()}"
    tmp.write_text(json.dumps(d))
    os.replace(tmp, folder / STATE)


def may_ever(agent: str, lead: str) -> bool:
    return agent != lead and not agent.startswith(NEVER)


def handoff(plan: Path, last_word: float | None) -> str:
    """Why its hand-over does not cover its last work; "" when it does."""
    try:
        written = plan.stat().st_mtime
    except OSError:
        return "it has written no RESUME_PLAN"
    if last_word is None or last_word - written > HANDOFF_S:
        return "its RESUME_PLAN is older than its last work"
    return ""


def taken(folder: Path, agent: str, team: str, size: int, session: str, now: float) -> None:
    """Written BEFORE its claude is closed: a supervisor that ends in between does not take it a second time today."""
    d = load(folder)
    members = {a: at for a, at in d["members"].items() if now - float(at) < AGAIN_S}
    save(folder, {"last": now, "members": {**members, agent: now},
                  "open": {"agent": agent, "team": team, "bytes": size, "session": session, "at": now}})  # fmt: skip


def put_off(folder: Path, agent: str, now: float) -> None:
    """It was not closed after all (it began to work in the same moment): another day's turn is not used up."""
    d = load(folder)
    save(folder, {"last": now, "members": {a: at for a, at in d["members"].items() if a != agent}, "open": None})  # fmt: skip


def note(folder: Path, what: str, freed: int, now: float) -> None:
    row = {"at": datetime.fromtimestamp(now).astimezone().isoformat(timespec="seconds"), "what": what[:80], "freed": max(0, freed), "practice": False}  # fmt: skip
    with (folder / store.DID).open("a") as f:
        f.write(json.dumps(row, separators=(",", ":")) + "\n")


def mb(size: int) -> int:
    return size // refresh.MB
