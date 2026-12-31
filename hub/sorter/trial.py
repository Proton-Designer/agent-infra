"""The trial and the accuracy of the sorter (docs/board/SPEC.md, part F): what it did or would do, his marks, what it cost.

`would` follows `hub/projects/service.land` and `_place` over the owners and settings of now. It writes nothing but his marks
and the corrections made of them. A correction holds the one-line summary and a domain, or "skip" for what is not worth
showing (hub/sorter/learning.py uses them).

Everything in a row is outside words; the page cleans and escapes it (hub/console/board_trial_view.py)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import aiosqlite

from hub.auth.deps import AuthContext
from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import new_id
from hub.domains import service as domains
from hub.domains.service import Owner
from hub.items.store import iso, when
from hub.messages import system_posts
from hub.projects import service as projects
from hub.rooms.errors import HubError

SHOWS = ("open", "marked", "all")
SKIP, UNCLEAR, NONE, REMOVED = "skip", "unclear", "none", "removed"  # rows that are no domain
PAGE = 20


@dataclass(frozen=True)
class Result:
    id: str
    source: str
    sender: str
    summary: str
    why: str
    at: str
    sorted_at: str
    sure: bool
    verdict: str
    domain_id: str | None
    domain: str  # its path, "" = none
    project: str  # the name of the project it is about, "" = none
    new: bool  # that name is a new one
    would: str
    categories: tuple[tuple[str, str], ...]  # (name, effect)
    mark: str | None
    belongs: str  # the domain he said it belongs to, ""
    landed: bool


@dataclass(frozen=True)
class Page:
    rows: tuple[Result, ...]
    older: str = ""  # the cursor of the next page


@dataclass(frozen=True)
class Count:
    key: str  # a domain id, or skip | unclear | none | removed | total
    name: str
    sorted: int = 0
    marked: int = 0
    right: int = 0

    @property
    def share(self) -> float | None:
        return self.right / self.marked if self.marked else None


@dataclass(frozen=True)
class Accuracy:
    rows: tuple[Count, ...]
    total: Count


@dataclass(frozen=True)
class Spell:
    sessions: int = 0
    conversations: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    seconds: float = 0.0
    failed: tuple[tuple[str, int], ...] = field(default=())  # (our code word, how often)


@dataclass(frozen=True)
class Spent:
    today: Spell
    week: Spell  # the last 7 days, today included
    waiting: int  # messages


async def _all(c: aiosqlite.Connection, sql: str, args: Sequence[Any] = ()) -> list[aiosqlite.Row]:
    async with c.execute(sql, tuple(args)) as cur:
        return list(await cur.fetchall())


def _listed(value: str | None) -> list[str]:
    try:
        got = json.loads(value) if value else []
    except ValueError:
        return []
    return [v for v in got if isinstance(v, str)] if isinstance(got, list) else []


# ---- what it would do -----------------------------------------------------------------------------
class _Now:
    """The owners, projects and settings of now, read once for a whole page."""

    def __init__(self) -> None:
        self.tree: dict[str, domains.Domain] = {}
        self.names: dict[tuple[str, str], str] = {}  # what the owner menu offers
        self.goals: dict[str, aiosqlite.Row] = {}
        self.assigned: dict[str, list[Owner]] = {}
        self.reached: set[str] = set()  # projects where a turn would go to somebody
        self.things: dict[tuple[str, str], str] = {}  # (source, outside id) -> project
        self.owners_on = True

    def open(self, goal_id: str | None) -> aiosqlite.Row | None:
        g = self.goals.get(goal_id or "")
        if g is None or g["deleted_at"] or g["archived_at"]:
            return None
        return g if g["status"] in ("active", "paused") else None

    def who(self, owners: Sequence[Owner]) -> str:
        words = [
            "you" if o.kind == "me" else _quoted(self.names.get((o.kind, o.id), o.id), 60, "")
            for o in owners
        ]
        return words[0] if len(words) == 1 else f"{', '.join(words[:-1])} and {words[-1]}"


def _quoted(text: str, n: int, marks: str = "“”") -> str:
    out = " ".join(str(text).split())
    out = out if len(out) <= n else out[: n - 1] + "…"
    return f"{marks[0]}{out}{marks[1]}" if marks else out


async def _now(
    c: aiosqlite.Connection, rows: Sequence[aiosqlite.Row], now: datetime, owners_on: bool
) -> _Now:
    n = _Now()
    n.owners_on = owners_on
    n.tree = {d.id: d for d in await domains.tree(c)}
    n.names = {(x.kind, x.id): x.name for x in await domains.choices(c, now)}
    n.goals = {g["id"]: g for g in await _all(c, projects._SELECT)}  # noqa: SLF001  what land looks at
    if not rows:
        return n
    aliases = [[r["source_id"], i] for r in rows for i in _listed(r["outside_ids"])]
    for t in await _all(
        c,
        "SELECT source_id, outside_id, goal_id FROM project_things WHERE (source_id, outside_id) IN"
        " (SELECT json_extract(value, '$[0]'), json_extract(value, '$[1]') FROM json_each(?))",
        (json.dumps(aliases),),
    ):
        n.things[t["source_id"], t["outside_id"]] = t["goal_id"]
    for a in await _all(
        c, "SELECT goal_id, agent_id, team_id FROM goal_assignees ORDER BY goal_id, rowid"
    ):
        owner = Owner("team", a["team_id"]) if a["team_id"] else Owner("agent", a["agent_id"])
        n.assigned.setdefault(a["goal_id"], []).append(owner)
    reached: dict[tuple[Owner, ...], bool] = {}  # by owners: the same ones are looked up once
    for goal_id, owners in n.assigned.items():
        key = tuple(owners)
        if key not in reached:
            reached[key] = bool(await domains.agents_for(c, key, now))
        if reached[key]:
            n.reached.add(goal_id)
    return n


def _asks(n: _Now, domain: str | None, guesses: Sequence[str]) -> str:
    fits = list(dict.fromkeys(([domain] if domain else []) + list(guesses)))[:3]
    words = [_quoted(n.tree[g].path, 130, "") for g in fits]
    if not words:
        return "Would ask you: it fits no domain."
    if len(words) == 1:
        return f"Would ask you: maybe {words[0]}."
    return f"Would ask you: it could be {', '.join(words[:-1])} or {words[-1]}."


def _would(n: _Now, r: aiosqlite.Row) -> str:
    """As hub/projects/service.land and _place decide, for a result that was not carried out."""
    if r["verdict"] == "skip":
        return "Would skip it."
    ids = [(r["source_id"], i) for i in _listed(r["outside_ids"])]
    known = [n.things[a] for a in ids if a in n.things]
    if ids and len(known) == len(ids):
        return "Would do nothing new: a project has these messages already."
    deleted = any(g in n.goals and n.goals[g]["deleted_at"] for g in known)
    over = bool(r["project_id"] and n.open(r["project_id"]) is None)
    gone = deleted or over
    if r["project_id"] in n.goals and n.goals[r["project_id"]]["deleted_at"]:
        deleted = True
    name = " ".join((r["new_project"] or "").split())[:60]
    target = None if gone else n.open(r["project_id"])
    if target is None and name and not gone:
        same = domains.same_name(name)
        named = [g for g in n.goals.values() if domains.same_name(g["title"]) == same]
        target = next((g for g in named if n.open(g["id"])), None)
        deleted = target is None and any(g["deleted_at"] for g in named)
        gone = deleted
    unclear = gone or r["verdict"] == "unclear"
    if unclear and target is not None and not target["unclear"]:
        target = None

    if target is not None:
        line = f"Would add a line to the project {_quoted(target['title'], 60)}"
        if unclear or r["verdict"] != "task":
            return f"{line} and wake nobody."
        if target["status"] != "active":
            return f"{line} and wake nobody: it is paused."
        if target["id"] not in n.reached:
            return f"{line} and wake nobody: no agent has it."
        if not n.owners_on:
            return f"{line} and wake nobody: handing out turns is off."
        return f"{line} and give {n.who(n.assigned[target['id']])} a turn."

    if gone:
        why = "you deleted a project on this subject" if deleted else "its project is over by now"
        return f"Would ask you: {why}."
    domain = r["domain_id"] if r["domain_id"] in n.tree else None
    guesses = [g for g in _listed(r["guesses"]) if g in n.tree]
    if unclear or any(g != domain for g in guesses):
        return _asks(n, domain, guesses)
    title = name or r["summary"][:60].strip() or "A new message"
    start = f"Would start a project {_quoted(title, 60)}"
    if r["verdict"] != "task":
        return f"{start} to keep track, and wake nobody."
    ask = f"{start} and ask you who takes it"
    if not r["sure"]:
        return f"{ask}: it isn’t sure."
    if domain is None:
        return f"{ask}: it has no domain."
    d = n.tree[domain]
    where = _quoted(d.path, 130, "")
    if not d.auto:
        return f"{ask}: {where} is not switched on."
    who = [o for o in d.owners if (o.kind, o.id) in n.names]
    if not who:
        return f"{ask}: {where} has no owner."
    return f"{start} and give it to {n.who(who)}."


def _did(n: _Now, r: aiosqlite.Row) -> str:
    """For one that was carried out: the past, with who has it now."""
    g = n.goals.get(r["project_id"] or "")
    if not r["project_id"]:
        return "Made nothing new of it."
    if g is not None and g["deleted_at"]:
        return "Went into a project you have since deleted."
    if g is None or g["archived_at"]:
        return "Went into a project that is not there any more."
    made, sorted_at = when(g["created_at"]), when(r["sorted_at"])
    new = bool(r["new_project"]) and g["found_by"] == projects.SORTER
    if not (new and made and sorted_at and abs(made - sorted_at) < timedelta(seconds=1)):
        return f"Added a line to the project {_quoted(g['title'], 60)}."
    owners = list(n.assigned.get(g["id"], []))
    if g["mine"]:
        owners.append(Owner("me", domains.ME))
    now = f"It is with {n.who(owners)} now." if owners else "It waits for you: nobody has it."
    return f"Started the project {_quoted(g['title'], 60)}. {now}"


# ---- the results ----------------------------------------------------------------------------------
def _cursor(before: str) -> tuple[str, str] | None:
    at, _, ident = before.partition("|")
    try:
        datetime.fromisoformat(at)
    except ValueError:
        return None
    return (at, ident) if ident.isalnum() else None


async def results(
    db: Database,
    now: datetime,
    *,
    show: str = "open",
    domain: str = "",
    limit: int = PAGE,
    before: str = "",
    keep: str = "",
    owners_on: bool = True,
) -> Page:
    """The newest first, paged by (sorted_at, id). `domain`: an id, or skip | unclear, as the accuracy rows count them.
    `keep`: one he has just marked stays in view."""
    where, args = [], []
    if show == "open":
        where.append("(r.mark IS NULL OR r.id = ?)")
        args.append(keep)
    elif show == "marked":
        where.append("r.mark IS NOT NULL")
    if domain in (SKIP, UNCLEAR):
        where.append("r.verdict = ?")
        args.append(domain)
    elif domain:
        where.append("r.domain_id = ? AND r.verdict IN ('task','context')")
        args.append(domain)
    if at := _cursor(before):
        where.append("(r.sorted_at < ? OR (r.sorted_at = ? AND r.id < ?))")
        args += [at[0], at[0], at[1]]
    sql = (
        "SELECT r.*, s.label AS source_label, h.name AS chat FROM sort_results r"
        " LEFT JOIN sources s ON s.id = r.source_id"
        " LEFT JOIN source_chats h ON h.source_id = r.source_id AND h.chat_id = r.thread_id"
        + (" WHERE " + " AND ".join(where) if where else "")
        + " ORDER BY r.sorted_at DESC, r.id DESC LIMIT ?"
    )
    async with db.read() as c:
        rows = await _all(c, sql, (*args, limit + 1))
        more, rows = len(rows) > limit, rows[:limit]
        n = await _now(c, rows, now, owners_on)
        cats = {k.id: k for k in await domains.categories(c)}
        belongs = {
            e["result_id"]: e["domain_id"]
            for e in await _all(
                c,
                "SELECT result_id, domain_id FROM sort_examples WHERE active=1 AND result_id IN"
                " (SELECT value FROM json_each(?)) ORDER BY at, id",
                (json.dumps([r["id"] for r in rows]),),
            )
        }
    out = []
    for r in rows:
        g = n.goals.get(r["project_id"] or "")
        said = belongs.get(r["id"]) if r["mark"] == "wrong" else None
        source = r["source_label"] or r["source_id"]
        out.append(
            Result(
                id=r["id"],
                source=f"{source}: {r['chat']}" if r["chat"] else source,
                sender=r["sender"],
                summary=r["summary"],
                why=r["why"],
                at=r["at"],
                sorted_at=r["sorted_at"],
                sure=bool(r["sure"]),
                verdict=r["verdict"],
                domain_id=r["domain_id"],
                domain=n.tree[r["domain_id"]].path if r["domain_id"] in n.tree else "",
                project=g["title"] if g else r["new_project"] or "",
                new=g is None and bool(r["new_project"]),
                would=_did(n, r) if r["landed"] else _would(n, r),
                categories=tuple(
                    (cats[k].name, cats[k].effect) for k in _listed(r["categories"]) if k in cats
                ),
                mark=r["mark"],
                belongs=n.tree[said].path if said in n.tree else "",
                landed=bool(r["landed"]),
            )
        )
    older = f"{rows[-1]['sorted_at']}|{rows[-1]['id']}" if more else ""
    return Page(tuple(out), older)


# ---- how often it was right -----------------------------------------------------------------------
async def accuracy(db: Database, now: datetime, days: int | None) -> Accuracy:
    """Per domain (a part by itself), plus what was unclear and what was skipped. A result counts for what the sorter chose.
    `days` None: all that is kept."""
    since = iso(now - timedelta(days=days)) if days else ""
    async with db.read() as c:
        got = await _all(
            c,
            "SELECT CASE WHEN verdict IN ('skip','unclear') THEN verdict ELSE COALESCE(domain_id, 'none') END AS k,"
            " COUNT(*) AS n, COUNT(mark) AS m, COALESCE(SUM(mark='right'), 0) AS r FROM sort_results"
            " WHERE sorted_at >= ? GROUP BY k",
            (since,),
        )
        tree = await domains.tree(c)
    by = {r["k"]: (r["n"], r["m"], r["r"]) for r in got}
    rows = [Count(d.id, d.path, *by.pop(d.id, (0, 0, 0))) for d in tree]
    last = [(UNCLEAR, "Unclear", by.pop(UNCLEAR, None)), (SKIP, "Skipped", by.pop(SKIP, None))]
    if NONE in by:
        rows.append(Count(NONE, "No domain", *by.pop(NONE)))
    if by:  # of domains that are gone
        rows.append(Count(REMOVED, "Removed domains", *map(sum, zip(*by.values(), strict=True))))
    rows += [Count(key, name, *v) for key, name, v in last if v]
    total = Count(
        "total",
        "All",
        sum(r.sorted for r in rows),
        sum(r.marked for r in rows),
        sum(r.right for r in rows),
    )
    return Accuracy(tuple(rows), total)


# ---- his mark -------------------------------------------------------------------------------------
async def mark(
    db: Database,
    ctx: AuthContext,
    result_id: str,
    right: bool | None,
    now: datetime,
    *,
    domain_id: str | None = None,
    skip: bool = False,
) -> None:
    """Right, wrong, or None = take the mark back. Wrong with a domain is also a correction for the next sessions, as
    `Sorting.learn` writes one; it is written here so that mark and correction are one write: stopped in between, neither is
    there, and pressing twice keeps one. `skip`: messages like it are not worth showing."""
    if ctx.agent_id != system_posts.OWNER or ctx.kind != "human":  # as hub/sorter/service._only_him
        raise HubError(403, "only Ayman can do this")
    wanted = domain_id if right is False and not skip else None
    verdict = "skip" if skip and right is False else None
    async with db.write() as c:
        rows = await _all(c, "SELECT * FROM sort_results WHERE id=?", (result_id,))
        if not rows:
            raise HubError(404, "it is no longer there")
        r = rows[0]
        if wanted and wanted not in {d.id for d in await domains.tree(c)}:
            raise HubError(422, "that domain is no longer there")
        had = await _all(
            c,
            "SELECT id, domain_id, verdict FROM sort_examples WHERE result_id=? AND active=1",
            (result_id,),
        )
        kept = next(
            (
                e["id"]
                for e in had
                if (wanted or verdict) and (e["domain_id"], e["verdict"]) == (wanted, verdict)
            ),
            None,
        )
        for e in had:
            if e["id"] != kept:
                await c.execute("UPDATE sort_examples SET active=0 WHERE id=?", (e["id"],))
            else:  # what a move had taught, he says himself now: moving the project back does not end it
                await c.execute("UPDATE sort_examples SET moved=0 WHERE id=?", (e["id"],))
        if (wanted or verdict) and kept is None:
            # its project is kept only when the domain stands: a project of the wrong one would teach the mistake
            project = r["project_id"] if wanted and wanted == r["domain_id"] else None
            await c.execute(
                "INSERT INTO sort_examples(id, result_id, source_id, about, domain_id, project_id, verdict, at)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (
                    new_id(),
                    result_id,
                    r["source_id"],
                    r["summary"],
                    wanted,
                    project,
                    verdict,
                    iso(now),
                ),
            )
            await audit(c, ctx.agent_id, "sorter.learn", result_id)
        word = None if right is None else "right" if right else "wrong"
        await c.execute(
            "UPDATE sort_results SET mark=?, marked_at=? WHERE id=?",
            (word, iso(now) if word else None, result_id),
        )
        await audit(c, ctx.agent_id, "sorter.mark", result_id, {"mark": word or "cleared"})


# ---- what it cost ---------------------------------------------------------------------------------
async def _spell(c: aiosqlite.Connection, since: str) -> Spell:
    # a batch without seconds never ran a session
    [r] = await _all(
        c,
        "SELECT COUNT(*) AS n, COALESCE(SUM(conversations), 0) AS k, COALESCE(SUM(tokens_in), 0) AS i,"
        " COALESCE(SUM(tokens_out), 0) AS o, COALESCE(SUM(seconds), 0) AS s FROM sort_batches"
        " WHERE started_at >= ? AND seconds IS NOT NULL",
        (since,),
    )
    failed = await _all(
        c,
        "SELECT COALESCE(result_code, '') AS code, COUNT(*) AS n FROM sort_batches"
        " WHERE started_at >= ? AND state IN ('failed','expired') GROUP BY code ORDER BY n DESC, code",
        (since,),
    )
    return Spell(r["n"], r["k"], r["i"], r["o"], r["s"], tuple((f["code"], f["n"]) for f in failed))


async def spent(db: Database, now: datetime, tz: str) -> Spent:
    zone = ZoneInfo(tz)
    today = now.astimezone(zone).date()
    midnight = datetime.combine(today, time(), zone)
    week = datetime.combine(today - timedelta(days=6), time(), zone)
    async with db.read() as c:
        [q] = await _all(c, "SELECT COUNT(*) AS n FROM sort_queue WHERE state='waiting'")
        return Spent(await _spell(c, iso(midnight)), await _spell(c, iso(week)), q["n"])
