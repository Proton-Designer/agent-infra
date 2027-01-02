"""Every live project has a note that is not older than what last happened to it. Nothing held that rule: the librarian looks only at
notes that changed, so a note that should have and did not was invisible, and the Brain stood still for a month with every check green.

    found = await compare(db, notes, now)       live subjects on the hub against the notes; writes nothing

Live subjects: teams that are not archived, active goals, ventures and projects in the facts that have not ended. The same name in two
of them is one subject. A project that exists nowhere on the hub cannot be seen here.

A note belongs to a subject when a goal names its Drive id, when its title or an alias is one of the subject's names, or when a name is
one part of the title ("FlowMetric - Decisions"). The newest of them counts. "Old" = more than 7 days behind the subject.

The notes come through `Notes`, three fields each and never a body (ADR 0001). `GraphNotes` asks brain-mcp the way the console's graph
page does (tool `graph_snapshot`, the read-only console token). It sees what that token may see, and no aliases yet: the runbook says
what the Brain has to add. When the notes cannot be read, the answer says why; it never says "no note" for want of an answer.

HUB_BRAIN_GAPS off | on | librarian, off by default. on: once a day, and at most once a week one line in the daily digest.
librarian: once a day, and what it finds goes to the librarian with the card decisions (hub/brain/decisions.py) instead of the
digest. GET /v1/brain/gaps compares at once, whatever the switch says."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Request

from hub import alive
from hub.auth.deps import AuthContext, current_agent, get_db
from hub.console import brain_graph
from hub.console.brain import REASONS, BrainFetchError
from hub.db.conn import Database
from hub.facts.words import key
from hub.rooms.errors import HubError
from hub.teams import common as cm

log = logging.getLogger("hub.brain")

STATE_KEY = "brain_gaps"
BEHIND = timedelta(days=7)
SAY_EVERY = timedelta(days=7)
LOOK_S = 3600.0
NAMED = 3  # subjects named in the digest line


@dataclass(frozen=True)
class Note:
    id: str  # Drive
    title: str
    changed: datetime | None  # when its text last changed
    aliases: tuple[str, ...] = ()


class NotesUnknown(Exception):
    """The notes could not be read, or not all of them. Its text is for people."""


class Notes(Protocol):
    async def all(self) -> list[Note]:
        """Every note there is, or NotesUnknown: a part of them would look like missing notes."""
        ...


class GraphNotes:
    def __init__(
        self,
        call: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]] = brain_graph.default_call,
    ) -> None:
        self._call = call

    async def all(self) -> list[Note]:
        try:
            raw = await self._call("graph_snapshot", {"max_nodes": 3000})  # the most it gives
        except BrainFetchError as e:
            raise NotesUnknown(REASONS.get(e.reason, e.reason)) from None
        except TimeoutError:
            raise NotesUnknown(REASONS["timeout"]) from None
        cut = raw.get("truncated")
        if not isinstance(cut, dict) or cut.get("nodes") or not raw.get("nodes"):
            raise NotesUnknown("the Brain did not give all of its notes")
        return [
            Note(
                str(n["id"]),
                str(n.get("title") or ""),
                _time(n.get("modified")),
                tuple(str(a) for a in n.get("aliases") or ()),
            )
            for n in raw["nodes"]
            if isinstance(n, dict) and n.get("id")
        ]


@dataclass
class Subject:
    name: str
    kinds: list[str]
    last: datetime  # the newest thing that happened to it on the hub
    keys: set[str]
    note_ids: set[str] = field(default_factory=set)


def _time(value: Any) -> datetime | None:
    try:
        at = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return at if at.tzinfo else at.replace(tzinfo=UTC)


async def subjects(db: Database) -> list[Subject]:
    found: list[Subject] = []

    def add(kind: str, names: list[str], last: str, note_ids: list[str] | None = None) -> None:
        keys = {k for n in names if (k := key(n))}
        at = _time(last)
        assert at is not None  # the hub's own stamps
        one = Subject(names[0], [kind], at, keys, set(note_ids or []))
        for old in [s for s in found if s.keys & keys]:  # known by one of these names already
            found.remove(old)
            one = Subject(
                old.name,
                [*old.kinds, *(k for k in one.kinds if k not in old.kinds)],
                max(old.last, one.last),
                old.keys | one.keys,
                old.note_ids | one.note_ids,
            )
        found.append(one)

    for r in await db.fetchall(
        "SELECT s.name, MAX(s.created_at, IFNULL((SELECT MAX(said_at) FROM facts f WHERE f.subject_id=s.id AND f.state='current'), '')) AS last,"
        " (SELECT json_group_array(a.label) FROM fact_aliases a WHERE a.subject_id=s.id) AS names"
        " FROM fact_subjects s WHERE s.kind IN ('venture','project') AND NOT EXISTS (SELECT 1 FROM facts f"
        " WHERE f.subject_id=s.id AND f.state='current' AND f.attribute='status' AND f.value='ended') ORDER BY s.id"
    ):
        add("venture", [r["name"], *json.loads(r["names"])], r["last"])
    for r in await db.fetchall(
        "SELECT t.id, t.name, MAX(t.created_at, IFNULL((SELECT MAX(updated_at) FROM tasks k WHERE k.team_id=t.id), '')) AS last"
        " FROM teams t WHERE t.status NOT IN ('archived','failed') ORDER BY t.id"
    ):
        add("team", [r["name"], r["id"]], r["last"])
    for r in await db.fetchall(
        "SELECT g.title, g.brain_refs, MAX(g.updated_at, IFNULL((SELECT MAX(updated_at) FROM tasks k WHERE k.goal_id=g.id), '')) AS last"
        " FROM goals g WHERE g.status='active' ORDER BY g.id"
    ):
        add("goal", [r["title"]], r["last"], [str(i) for i in json.loads(r["brain_refs"])])
    return found


def _names(n: Note) -> set[str]:
    return {key(x) for x in (n.title, *n.title.split(" - "), *n.aliases)} - {"", "index"}


async def compare(db: Database, notes: Notes, now: datetime) -> dict[str, Any]:
    live = await subjects(db)
    out: dict[str, Any] = {
        "at": _iso(now),
        "subjects": len(live),
        "no_note": [],
        "old": [],
        "why": None,
    }
    try:
        every = [(n, _names(n)) for n in await notes.all()]
    except NotesUnknown as e:
        return {**out, "why": str(e)}
    for s in sorted(live, key=lambda s: s.last, reverse=True):
        said = {"subject": s.name, "kinds": s.kinds, "last_activity": _iso(s.last)}
        mine = [n for n, names in every if n.id in s.note_ids or names & s.keys]
        if not mine:
            out["no_note"].append(said)
            continue
        dated = [(n.changed, n) for n in mine if n.changed is not None]
        if len(dated) < len(mine):
            continue  # one without a date may be the newest: nothing can be said
        changed, note = max(dated, key=lambda d: d[0])
        if s.last - changed > BEHIND:
            out["old"].append(
                {**said, "note": note.title, "note_id": note.id, "changed": _iso(changed), "days_behind": (s.last - changed).days}
            )  # fmt: skip
    return out


def _iso(t: datetime) -> str:
    return t.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


# ---- once a day, and one line a week -----------------------------------------------------------------
async def _kept(db: Database) -> dict[str, Any]:
    row = await db.fetchone("SELECT value FROM hub_state WHERE key=?", (STATE_KEY,))
    return json.loads(row["value"]) if row and row["value"] else {}


async def look(db: Database, notes: Notes, now: datetime, tz: ZoneInfo, tell: bool = True) -> bool:
    """The day's comparison, once. False = the notes could not be read: tried again in an hour."""
    kept, today = await _kept(db), now.astimezone(tz).date()
    if kept.get("day") == today.isoformat() and kept["found"]["why"] is None:
        return True
    found = await compare(db, notes, now)
    say = kept.get(
        "say_on"
    )  # the day whose digest has the line; fixed here, so that reading the digest writes nothing
    anything = found["no_note"] or found["old"] or found["why"]
    if not tell:
        say = None
    elif anything and (say is None or today - date.fromisoformat(say) >= SAY_EVERY):
        say = today.isoformat()
    async with db.write() as c:
        await c.execute(
            "INSERT INTO hub_state(key, value, updated_at, updated_by) VALUES (?,?,?,'brain')"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (
                STATE_KEY,
                json.dumps({"day": today.isoformat(), "tz": tz.key, "say_on": say, "found": found}),
                _iso(now),
            ),
        )
    return found["why"] is None


async def loop(
    db: Database, notes: Notes, tz: str, every_s: float = LOOK_S, tell: bool = True
) -> None:
    while True:
        try:
            if await look(db, notes, datetime.now(UTC), ZoneInfo(tz), tell):
                alive.beat()
        except Exception:
            log.exception("comparing projects with notes failed")
        await asyncio.sleep(every_s)


def _list(items: list[dict[str, Any]]) -> str:
    names = ", ".join(str(i["subject"])[:60] for i in items[:NAMED])
    return names + (f" and {len(items) - NAMED} more" if len(items) > NAMED else "")


async def digest_line(db: Database, now: datetime) -> str:
    """Empty on every day but the one `look` picked. It is one line, whatever it found."""
    kept = await _kept(db)
    if not kept or kept["say_on"] != now.astimezone(ZoneInfo(kept["tz"])).date().isoformat():
        return ""
    found = kept["found"]
    if found["why"]:
        return f"Brain: projects could not be compared with their notes ({found['why']})."
    parts = [
        f"{label}: {_list(found[what])}"
        for what, label in (("no_note", "no note"), ("old", "note older than the work"))
        if found[what]
    ]
    return "Brain, " + "; ".join(parts) + "." if parts else ""


# ---- by hand ------------------------------------------------------------------------------------------
router = APIRouter(prefix="/v1/brain", tags=["brain"])


@router.get("/gaps")
async def get_gaps(
    request: Request,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    if not (cm.is_owner(ctx) or cm.is_admin(ctx)):
        raise HubError(403, "only the owner or an admin: it spans every team and goal")
    return await compare(db, request.app.state.brain_notes, datetime.now(UTC))
