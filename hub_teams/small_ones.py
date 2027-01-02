"""SHIP-BETWEEN: small changes that are live without a full check, when nobody looks after them any more.

Their ship checks them or takes them back within 75 minutes (foundry/ship/between.py), but only while its process lives. The
supervisor reads the note it leaves in the git folder, and when that is still open well past the limit it tells the lead, once.
It checks nothing and takes nothing back: with the ship gone, somebody has to look first."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from hub_teams.spec import TeamSpec

NOTE, TOLD = "ship-between.json", "ship-between.told"
EVERY_S = 300.0
# the ship's own 75 minutes (between.LIVE_S), then the turn to deploy and the deploy that takes them back
LATE_S = 4500.0 + 1200.0


@dataclass(frozen=True)
class Left:
    since: float  # when the first of them went live
    cards: tuple[str, ...]
    by: str  # who shipped the newest
    before: str  # what was live before them


def git_folder(home: Path) -> Path | None:
    """The git folder all worktrees of this repository share; None when `home` is not the top of one."""
    dot = home / ".git"
    if dot.is_dir():
        return dot
    try:
        at = (home / dot.read_text().removeprefix("gitdir:").strip()).resolve()
    except (OSError, ValueError):
        return None
    return at.parent.parent if at.parent.name == "worktrees" else None


def left(folder: Path, now: float) -> Left | None:
    """What the note says is live unchecked for too long. None also when they were taken back: then the team was told by the ship."""
    try:
        got = json.loads((folder / NOTE).read_text())
        small = got["small"]
        if got.get("red") or not small or now - float(small[0]["at"]) < LATE_S:
            return None
        return Left(
            float(small[0]["at"]),
            tuple(str(s["card"]) for s in small),
            str(small[-1].get("by") or ""),
            str(got["before"]),
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None  # no note, or not one a ship would read either: the next ship says so


def tell(teams: Iterable[TeamSpec], now: float, send: Callable[[str, str], None]) -> list[str]:
    """Once for each set of them, also over a restart: the lead of whoever shipped them, else of the first team in that repository.
    The leads that were told."""
    at: dict[Path, list[TeamSpec]] = {}
    for spec in teams:
        if folder := git_folder(spec.home_dir):
            at.setdefault(folder, []).append(spec)
    told = []
    for folder, specs in at.items():
        found = left(folder, now)
        if found is None:
            continue
        mark = folder / TOLD
        if mark.exists() and mark.read_text() == str(found.since):
            continue
        theirs = [s for s in specs if found.by in {m.agent_id for m in s.members}]
        lead = (theirs or specs)[0].lead.agent_id
        send(
            lead,
            f"Small changes are live without a full check since {datetime.fromtimestamp(found.since):%-I:%M %p}, longer than the 75 "
            f"minutes allowed, and the ship that looked after them seems to have ended. Cards: {', '.join(found.cards)}. Please run "
            f"the full check of main. Green: the next ship closes this. Red: deploy {found.before[:12]}, which was live before "
            "them, and send the cards back.",
        )
        mark.write_text(str(found.since))  # only once it was sent
        told.append(lead)
    return told
