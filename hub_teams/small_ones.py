"""SHIP-BETWEEN: small changes that are live without a full check, when nobody looks after them any more.

Their ship checks them, takes them back or says that it could not (foundry/ship/between.py), but only while its process lives. The
supervisor reads the note it leaves in the git folder and tells the lead, once: when something in it has been live unchecked well
past a ship's time (counted from the oldest, so that later ones do not push that out), and when it says that they are being taken back and not that the team was told how that ended.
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
# after the oldest unchecked one went live: a ship's own 75 minutes (between.LAST_S), then the turn to deploy and the deploy that takes them back
LATE_S = 4500.0 + 1200.0
BACK_S = 1800.0  # after a red check: the deploy of what was live before, and telling the team


@dataclass(frozen=True)
class Left:
    since: float  # when the first of them went live
    cards: tuple[str, ...]
    by: str  # who shipped the newest
    before: str  # what was live before them
    red: bool  # their check was red, and nobody said how taking them back ended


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
    """What the note says is live unchecked for too long, or was red and perhaps not taken back. None when the ship told the team
    that it took them back."""
    try:
        got = json.loads((folder / NOTE).read_text())
        small, red = got["small"], bool(got.get("red"))
        if not small or (red and got.get("told")):
            return None
        oldest = float(small[0]["at"])
        if now < (float(got.get("red_at") or oldest) + BACK_S if red else oldest + LATE_S):
            return None
        return Left(
            oldest,
            tuple(str(s["card"]) for s in small),
            str(small[-1].get("by") or ""),
            str(got["before"]),
            red,
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None  # no note, or not one a ship would read either: the next ship says so


def _line(found: Left) -> str:
    since, cards = f"{datetime.fromtimestamp(found.since):%-I:%M %p}", ", ".join(found.cards)
    if found.red:
        return (
            f"The full check of small changes that went live from {since} on was RED, and the ship that was taking them back ended "
            f"before it said how that went. They may still be live. Cards: {cards}. Please look at once: when the live commit is not "
            f"{found.before[:12]} (live before them) or a later green one, deploy {found.before[:12]}, send the cards back and "
            "repair main with a revert commit."
        )
    return (
        f"Small changes are live without a full check since {since}, longer than one ship may take. Cards: {cards}. Please look at "
        "`agent-job status`: when no full check of main runs, run it. Green: the next ship closes this. Red: deploy "
        f"{found.before[:12]}, which was live before them, and send the cards back."
    )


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
        mark, which = folder / TOLD, f"{found.since}{' red' if found.red else ''}"
        if mark.exists() and mark.read_text() == which:
            continue
        theirs = [s for s in specs if found.by in {m.agent_id for m in s.members}]
        lead = (theirs or specs)[0].lead.agent_id
        send(lead, _line(found))
        mark.write_text(which)  # only once it was sent
        told.append(lead)
    return told
