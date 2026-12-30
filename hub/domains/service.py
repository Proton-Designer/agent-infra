"""Domains, their owners and the categories of what counts as important (docs/board/DESIGN.md, 4A).

The reads take an open connection `c` (inside `db.write()`, so that what is decided on them still holds). The writes take the
database and who asks: only Ayman's own session changes anything here, each change decides inside one write and is audited with
ids and counts, never with names or words.

The built-in categories keep their entries where the collectors read them (hub_state `collect_*`)."""

from __future__ import annotations

import json
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

import aiosqlite

from hub.agents import services
from hub.auth.deps import AuthContext
from hub.collectors import rules as mail
from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import new_id
from hub.domains.mode import board_mode
from hub.invisible import is_invisible
from hub.rooms.errors import HubError
from hub.teams import assignable
from hub.trust import service as trust

ME = "ayman"
REST = ""  # the domain id of "Haiku isn't sure"
SEEDED_KEY = "board_seeded"
CLASH_KEY = "board_clash"
CLASH = ("first", "ask")
EFFECTS = ("night", "now", "board", "digest")
BUILTIN_KEYS = {"critical": mail.CRITICAL_KEY, "named": mail.NAMED_KEY, "words": mail.WORDS_KEY}

NAME_MAX, DESCRIPTION_MAX, ENTRY_MAX = 60, 200, 80
MAX_DOMAINS, MAX_PARTS, MAX_OWNERS, MAX_CATEGORIES, MAX_ENTRIES = 40, 30, 30, 30, 200

# name, description, parts (name, description): the starting content of the approved mockup. Owners are his to decide
START: tuple[tuple[str, str, tuple[tuple[str, str], ...]], ...] = (
    ("School", "UT Dallas, classes, exams, professors", ()),
    ("Work", "Your job: shifts, trainings, HR", ()),
    ("Business", "Everything you’re building or selling", (
        ("Tenure", "Company Brain, business library"),
        ("Yuen AI", "The launch, community automation"),
        ("Brew Grit", "Outreach"),
    )),
    ("Agent Hub", "The hub, Brain, Jarvis, agent teams", ()),
    ("Personal", "Travel, renewals, bills, family", ()),
)  # fmt: skip
BUILTIN: tuple[tuple[str, str, str, str], ...] = (  # builtin, name, what, effect
    ("critical", "Important senders", "Companies or addresses, like your bank.", "now"),
    ("named", "Important people", "People whose messages you don’t want to miss.", "board"),
    ("words", "Critical words", "Words in a title, like “board meeting”.", "night"),
)


@dataclass(frozen=True)
class Owner:
    kind: Literal["agent", "team", "me"]
    id: str  # me: id = "ayman"


@dataclass(frozen=True)
class Domain:
    id: str
    name: str
    path: str
    description: str
    parent_id: str | None
    auto: bool
    owners: tuple[Owner, ...]  # resolved


@dataclass(frozen=True)
class Choice:
    kind: Literal["agent", "team", "me"]
    id: str
    name: str
    listed: bool = True  # offered in an owner menu; a service or a test identity is not, unless it is already ticked
    team: str = ""  # an agent's team, for the menu's grouping
    able: bool = True  # False: shown greyed in a picker, it cannot take tasks yet


@dataclass(frozen=True)
class Category:
    id: str
    name: str
    what: str
    effect: Literal["night", "now", "board", "digest"]
    values: tuple[str, ...]
    builtin: str | None = None


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


async def _all(c: aiosqlite.Connection, sql: str, params: tuple = ()) -> list[aiosqlite.Row]:
    async with c.execute(sql, params) as cur:
        return list(await cur.fetchall())


async def _one(c: aiosqlite.Connection, sql: str, params: tuple = ()) -> aiosqlite.Row | None:
    async with c.execute(sql, params) as cur:
        return await cur.fetchone()


async def _state(c: aiosqlite.Connection, key: str) -> str | None:
    row = await _one(c, "SELECT value FROM hub_state WHERE key=?", (key,))
    return row["value"] if row else None


async def _put(
    c: aiosqlite.Connection, key: str, value: str, now: datetime, who: str = "board"
) -> None:
    await c.execute(
        "INSERT INTO hub_state(key, value, updated_at, updated_by) VALUES (?,?,?,?)"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at,"
        " updated_by=excluded.updated_by",
        (key, value, _iso(now), who),
    )


# ---- the starting content
async def seed(c: aiosqlite.Connection, now: datetime) -> bool:
    """Once in the life of a database: what he deletes afterwards does not come back."""
    if await _state(c, SEEDED_KEY):
        return False
    at = _iso(now)
    if not await _one(c, "SELECT 1 FROM domains"):
        sql = "INSERT INTO domains(id, parent_id, name, description, position, created_at, updated_at) VALUES (?,?,?,?,?,?,?)"
        for n, (name, what, parts) in enumerate(START):
            top = new_id()
            await c.execute(sql, (top, None, name, what, n, at, at))
            for m, (part, about) in enumerate(parts):
                await c.execute(sql, (new_id(), top, part, about, m, at, at))
    if not await _one(c, "SELECT 1 FROM board_categories"):
        for n, (builtin, name, what, effect) in enumerate(BUILTIN):
            await c.execute(
                "INSERT INTO board_categories(id, name, what, effect, builtin, position, created_at) VALUES (?,?,?,?,?,?,?)",
                (new_id(), name, what, effect, builtin, n, at),
            )
    await _put(c, SEEDED_KEY, "1", now)
    return True


async def ensure_seeded(db: Database, default_mode: str, now: datetime) -> None:
    """For whoever is about to use the board. While it is off nothing is written."""
    if await board_mode(db, default_mode) == "off":
        return
    if await db.fetchone("SELECT 1 FROM hub_state WHERE key=?", (SEEDED_KEY,)):
        return
    async with db.write() as c:
        await seed(c, now)  # looks at the flag again, inside the write


# ---- reads
async def _owner_rows(c: aiosqlite.Connection) -> dict[str, tuple[Owner, ...]]:
    out: dict[str, list[Owner]] = {}
    for r in await _all(c, "SELECT * FROM domain_owners ORDER BY domain_id, position"):
        out.setdefault(r["domain_id"], []).append(Owner(r["owner_kind"], r["owner_id"]))
    return {k: tuple(v) for k, v in out.items()}


async def own_lists(c: aiosqlite.Connection) -> dict[str, tuple[Owner, ...]]:
    """What is chosen on a row itself, by domain id (REST for "Haiku isn't sure"). No entry = "same as the domain" for a part
    and "not decided" for a domain; an empty one is a part that nobody owns although its domain has owners."""
    own = await _owner_rows(c)
    ids = [r["id"] for r in await _all(c, "SELECT id FROM domains WHERE own_owners=1")]
    return {i: own.get(i, ()) for i in ids} | {REST: own.get(REST, ())}


async def tree(c: aiosqlite.Connection) -> list[Domain]:
    """Each domain followed by its parts, in his order."""
    rows = await _all(c, "SELECT * FROM domains ORDER BY position, created_at, id")
    own = await own_lists(c)
    out = []
    for top in (r for r in rows if r["parent_id"] is None):
        mine = own.get(top["id"], ())
        out.append(
            Domain(
                top["id"],
                top["name"],
                top["name"],
                top["description"],
                None,
                bool(top["auto"]),
                mine,
            )
        )
        for r in (r for r in rows if r["parent_id"] == top["id"]):
            out.append(
                Domain(r["id"], r["name"], f"{top['name']} › {r['name']}", r["description"], top["id"],
                       bool(r["auto"]), own.get(r["id"], mine))
            )  # fmt: skip
    return out


async def owners_of(c: aiosqlite.Connection, domain_id: str | None) -> tuple[Owner, ...]:
    """The part's, else its domain's, else nobody. None = who gets what Haiku is not sure about."""
    own = await own_lists(c)
    if domain_id is None:
        return own[REST]
    row = await _one(c, "SELECT parent_id FROM domains WHERE id=?", (domain_id,))
    if row is None:
        return ()
    if domain_id in own:
        return own[domain_id]
    return own.get(row["parent_id"], ()) if row["parent_id"] else ()


async def _live_agent(c: aiosqlite.Connection, agent_id: str, now: datetime) -> bool:
    """One that can own things: not revoked or expired, a permanent agent, not a person and not from outside."""
    row = await _one(
        c,
        "SELECT expires_at FROM agents WHERE id=? AND revoked_at IS NULL AND trust_tier != 'external'"
        " AND kind NOT IN ('human','system') AND lifecycle='permanent'",
        (agent_id,),
    )
    at = now.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    return row is not None and not (row["expires_at"] and row["expires_at"] <= at)


async def agents_for(
    c: aiosqlite.Connection, owners: Iterable[Owner], now: datetime | None = None
) -> list[str]:
    """Agent ids in the order they are asked. A team answers with its lead; "me" and agents that are gone are left out."""
    now = now or datetime.now(UTC)
    out: list[str] = []
    for o in owners:
        agent: str | None = o.id if o.kind == "agent" else None
        if o.kind == "team":
            team = await _one(
                c, "SELECT lead_agent_id FROM teams WHERE id=? AND status != 'archived'", (o.id,)
            )
            agent = team["lead_agent_id"] if team else None
        if agent and agent not in out and await _live_agent(c, agent, now):
            out.append(agent)
    return out


async def choices(
    c: aiosqlite.Connection, now: datetime | None = None, *, outside: bool = False
) -> list[Choice]:
    """What the owner menu offers: You, then agents, then teams. An agent is shown by its id: a shown name can be made to look
    like another's."""
    now = now or datetime.now(UTC)
    out = [Choice("me", ME, "You")]
    for r in await _all(
        c,
        f"SELECT {assignable.COLUMNS}, (SELECT t.name FROM team_members m JOIN teams t ON t.id=m.team_id"  # noqa: S608
        " WHERE m.agent_id=a.id AND m.removed_at IS NULL AND t.status!='archived' ORDER BY lower(t.name) LIMIT 1) AS team"
        " FROM agents a WHERE a.revoked_at IS NULL ORDER BY a.id",
    ):
        if await _live_agent(c, r["id"], now):
            listed = assignable.assignable_agent(dict(r), r["team"] is not None, now)
            out.append(Choice("agent", r["id"], r["id"], listed, r["team"] or ""))
    if outside:  # for a picker to show, greyed: agents from outside own nothing, so no check of owners asks for them
        at = now.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        out += [
            Choice("agent", r["id"], r["id"], able=False)
            for r in await _all(
                c,
                "SELECT id FROM agents WHERE revoked_at IS NULL AND trust_tier='external' AND kind NOT IN ('human','system')"
                " AND lifecycle='permanent' AND (expires_at IS NULL OR expires_at > ?) ORDER BY id",
                (at,),
            )
            if not services.is_service(r["id"])
        ]
    teams = await _all(
        c, "SELECT id, name FROM teams WHERE status != 'archived' ORDER BY lower(name), id"
    )
    out += [Choice("team", r["id"], r["name"]) for r in teams]
    return out


def _listed(value: str | None) -> tuple[str, ...]:
    try:
        got = json.loads(value) if value else []
    except ValueError:
        return ()
    return tuple(v for v in got if isinstance(v, str)) if isinstance(got, list) else ()


async def categories(c: aiosqlite.Connection) -> list[Category]:
    out = []
    for r in await _all(c, "SELECT * FROM board_categories ORDER BY position, created_at, id"):
        values = (
            _listed(await _state(c, BUILTIN_KEYS[r["builtin"]]))
            if r["builtin"]
            else _listed(r["entries"])
        )
        out.append(Category(r["id"], r["name"], r["what"], r["effect"], values, r["builtin"]))
    return out


async def clash(c: aiosqlite.Connection) -> str:
    got = await _state(c, CLASH_KEY)
    return got if got in CLASH else CLASH[0]


# ---- what may be typed
def cleaned(text: str) -> str:
    """One line, without control characters and without characters a person cannot see."""
    return " ".join(
        "".join(
            ch
            for ch in " ".join(text.split())
            if not is_invisible(ch) and unicodedata.category(ch) not in ("Cc", "Cs")
        ).split()
    )


def _text(text: str, n: int, what: str, *, needed: bool = True) -> str:
    out = cleaned(text)
    if needed and not out:
        raise HubError(422, f"write {what}")
    if len(out) > n:
        raise HubError(422, f"{what} has at most {n} characters")
    return out


def same_name(name: str) -> str:
    """What two names are compared by."""
    return unicodedata.normalize("NFKC", name).casefold()


def _name(text: str) -> str:
    out = _text(text, NAME_MAX, "a name")
    if "›" in out:
        raise HubError(422, "a name cannot hold the sign ›")
    return out


async def _him(db: Database, ctx: AuthContext, what: str) -> None:
    if not trust.is_owner(ctx):
        await trust.refuse(db, ctx, f"board.{what}")


async def _domain(c: aiosqlite.Connection, domain_id: str) -> aiosqlite.Row:
    row = await _one(c, "SELECT * FROM domains WHERE id=?", (domain_id,))
    if row is None:
        raise HubError(404, "it is no longer there")
    return row


async def _free_name(
    c: aiosqlite.Connection, parent_id: str | None, name: str, but: str | None = None
) -> None:
    for r in await _all(c, "SELECT id, name FROM domains WHERE parent_id IS ?", (parent_id,)):
        if r["id"] != but and same_name(r["name"]) == same_name(name):
            raise HubError(409, f"you already have that {'part' if parent_id else 'domain'}")


# ---- domains
async def add_domain(
    db: Database,
    ctx: AuthContext,
    name: str,
    now: datetime,
    *,
    parent_id: str | None = None,
    description: str = "",
) -> str:
    """A domain, or with `parent_id` a part of one."""
    await _him(db, ctx, "domain.add")
    name = _name(name)
    description = _text(description, DESCRIPTION_MAX, "a description", needed=False)
    async with db.write() as c:
        if parent_id is not None and (await _domain(c, parent_id))["parent_id"] is not None:
            raise HubError(422, "a part has no parts")
        await _free_name(c, parent_id, name)
        row = await _one(
            c,
            "SELECT COUNT(*) AS n, COALESCE(MAX(position), -1) AS top FROM domains WHERE parent_id IS ?",
            (parent_id,),
        )
        assert row is not None
        if row["n"] >= (MAX_PARTS if parent_id else MAX_DOMAINS):
            raise HubError(422, "that is as many as there can be")
        new = new_id()
        await c.execute(
            "INSERT INTO domains(id, parent_id, name, description, position, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
            (new, parent_id, name, description, row["top"] + 1, _iso(now), _iso(now)),
        )
        await audit(c, ctx.agent_id, "board.domain.add", new, {"parent": parent_id})
    return new


async def edit_domain(
    db: Database,
    ctx: AuthContext,
    domain_id: str,
    now: datetime,
    *,
    name: str | None = None,
    description: str | None = None,
) -> None:
    """Rename, describe or both. None = leave it."""
    await _him(db, ctx, "domain.edit")
    name = None if name is None else _name(name)
    if description is not None:
        description = _text(description, DESCRIPTION_MAX, "a description", needed=False)
    async with db.write() as c:
        row = await _domain(c, domain_id)
        if name is not None:
            await _free_name(c, row["parent_id"], name, domain_id)
        await c.execute(
            "UPDATE domains SET name=COALESCE(?, name), description=COALESCE(?, description), updated_at=? WHERE id=?",
            (name, description, _iso(now), domain_id),
        )
        await audit(c, ctx.agent_id, "board.domain.edit", domain_id)


async def remove_domain(db: Database, ctx: AuthContext, domain_id: str) -> int:
    """With its parts and their owners. How many rows went."""
    await _him(db, ctx, "domain.remove")
    async with db.write() as c:
        await _domain(c, domain_id)
        ids = [domain_id] + [
            r["id"] for r in await _all(c, "SELECT id FROM domains WHERE parent_id=?", (domain_id,))
        ]
        for i in ids:
            await c.execute("DELETE FROM domain_owners WHERE domain_id=?", (i,))
        await c.execute("DELETE FROM domains WHERE id=?", (domain_id,))  # parts go by the cascade
        await audit(c, ctx.agent_id, "board.domain.remove", domain_id, {"domains": len(ids)})
    return len(ids)


async def set_auto(db: Database, ctx: AuthContext, domain_id: str, on: bool, now: datetime) -> None:
    """A sorted task of this domain goes to its owner by itself."""
    await _him(db, ctx, "domain.auto")
    async with db.write() as c:
        await _domain(c, domain_id)
        await c.execute(
            "UPDATE domains SET auto=?, updated_at=? WHERE id=?", (int(on), _iso(now), domain_id)
        )
        await audit(c, ctx.agent_id, "board.domain.auto", domain_id, {"on": on})


# ---- owners
Op = Literal["add", "remove", "lead", "same", "own"]


def apply_op(
    own: Sequence[Owner] | None, base: Sequence[Owner], op: Op, owner: Owner | None = None
) -> list[Owner] | None:
    """One press in the owner menu. `own` = what is chosen on the row (None = same as `base`, or nothing decided). Answers the
    new choice. add/remove/lead start from what is chosen on the row itself: ticking someone on a row that says "same as"
    chooses different owners."""
    if op == "same":
        return None
    if op == "own":
        return list(base if own is None else own)
    if owner is None:
        raise HubError(422, "choose who")
    if op == "remove" and own is None:
        return (
            None  # a stale page: nobody is chosen on the row itself, so there is nobody to take off
        )
    now = list(own or ())
    if op == "add":
        return now if owner in now else [*now, owner]
    if op == "remove":
        return [o for o in now if o != owner]
    if owner not in now:
        raise HubError(409, "it is no longer ticked")
    return [owner, *(o for o in now if o != owner)]


async def check_owners(
    c: aiosqlite.Connection,
    owners: Sequence[Owner],
    had: Sequence[Owner] = (),
    now: datetime | None = None,
) -> list[Owner]:
    """Without doubles. Who is new on the list must be one the menu offers; who is on it already may stay though gone."""
    offered = {Owner(x.kind, x.id) for x in await choices(c, now)}
    out = list(dict.fromkeys(owners))
    if len(out) > MAX_OWNERS:
        raise HubError(422, f"at most {MAX_OWNERS} owners")
    if any(o not in offered and o not in had for o in out):
        raise HubError(422, "there is no such agent or team")
    return out


async def _write_owners(
    c: aiosqlite.Connection,
    ctx: AuthContext,
    domain_id: str,
    owners: Sequence[Owner] | None,
    now: datetime,
    base: Sequence[Owner] = (),  # the domain's, which a part may copy though one of them is gone
) -> None:
    """Inside the caller's write. None = the same as the domain (a part), or not decided. A domain and "Haiku isn't sure" have
    nothing to inherit, so an empty list is None for them."""
    part = False
    if domain_id != REST:
        part = (await _domain(c, domain_id))["parent_id"] is not None
    had = (await _owner_rows(c)).get(domain_id, ())
    new = [] if owners is None else await check_owners(c, owners, (*had, *base), now)
    await c.execute("DELETE FROM domain_owners WHERE domain_id=?", (domain_id,))
    for n, o in enumerate(new):
        await c.execute(
            "INSERT INTO domain_owners(domain_id, position, owner_kind, owner_id) VALUES (?,?,?,?)",
            (domain_id, n, o.kind, o.id),
        )
    if domain_id != REST:
        own = owners is not None and (part or bool(new))
        await c.execute(
            "UPDATE domains SET own_owners=?, updated_at=? WHERE id=?",
            (int(own), _iso(now), domain_id),
        )
    await audit(
        c, ctx.agent_id, "board.domain.owners", domain_id or None,
        {"owners": len(new), "inherit": owners is None},
    )  # fmt: skip


async def set_owners(
    db: Database, ctx: AuthContext, domain_id: str, owners: Sequence[Owner] | None, now: datetime
) -> None:
    """The whole choice of one row, the lead first. `domain_id` REST = "Haiku isn't sure"."""
    await _him(db, ctx, "domain.owners")
    async with db.write() as c:
        await _write_owners(c, ctx, domain_id, owners, now)


async def change_owners(
    db: Database,
    ctx: AuthContext,
    domain_id: str,
    op: Op,
    owner: Owner | None,
    now: datetime,
) -> None:
    """One press, worked out on what is there inside the write, so that two presses at once both count."""
    await _him(db, ctx, "domain.owners")
    async with db.write() as c:
        own = await own_lists(c)
        base: tuple[Owner, ...] = ()
        if domain_id != REST:
            parent = (await _domain(c, domain_id))["parent_id"]
            base = own.get(parent, ()) if parent else ()
            if op in ("same", "own") and not parent:
                raise HubError(422, "a domain has nothing to be the same as")
        chosen = own.get(domain_id)
        await _write_owners(c, ctx, domain_id, apply_op(chosen, base, op, owner), now, base)


async def set_clash(db: Database, ctx: AuthContext, value: str, now: datetime) -> None:
    await _him(db, ctx, "clash")
    if value not in CLASH:
        raise HubError(422, "choose one of the two")
    async with db.write() as c:
        await _put(c, CLASH_KEY, value, now, ctx.agent_id)
        await audit(c, ctx.agent_id, "board.clash", None, {"to": value})


# ---- categories
async def _category(c: aiosqlite.Connection, category_id: str) -> aiosqlite.Row:
    row = await _one(c, "SELECT * FROM board_categories WHERE id=?", (category_id,))
    if row is None:
        raise HubError(404, "it is no longer there")
    return row


def _effect(effect: str) -> str:
    if effect not in EFFECTS:
        raise HubError(422, "choose what happens")
    return effect


async def add_category(
    db: Database, ctx: AuthContext, name: str, what: str, effect: str, now: datetime
) -> str:
    await _him(db, ctx, "category.add")
    name, effect = _text(name, NAME_MAX, "a name"), _effect(effect)
    what = _text(what, DESCRIPTION_MAX, "what to look for", needed=False)
    async with db.write() as c:
        rows = await _all(c, "SELECT name, position FROM board_categories")
        if any(same_name(r["name"]) == same_name(name) for r in rows):
            raise HubError(409, "you already have that category")
        if len(rows) >= MAX_CATEGORIES:
            raise HubError(422, "that is as many as there can be")
        new = new_id()
        await c.execute(
            "INSERT INTO board_categories(id, name, what, effect, position, created_at) VALUES (?,?,?,?,?,?)",
            (new, name, what, effect, max((r["position"] for r in rows), default=-1) + 1, _iso(now)),
        )  # fmt: skip
        await audit(c, ctx.agent_id, "board.category.add", new, {"effect": effect})
    return new


async def remove_category(db: Database, ctx: AuthContext, category_id: str) -> None:
    await _him(db, ctx, "category.remove")
    async with db.write() as c:
        if (await _category(c, category_id))["builtin"]:
            raise HubError(422, "this one stays: empty its list instead")
        await c.execute("DELETE FROM board_categories WHERE id=?", (category_id,))
        await audit(c, ctx.agent_id, "board.category.remove", category_id)


async def set_effect(db: Database, ctx: AuthContext, category_id: str, effect: str) -> None:
    await _him(db, ctx, "category.effect")
    effect = _effect(effect)
    async with db.write() as c:
        await _category(c, category_id)
        await c.execute("UPDATE board_categories SET effect=? WHERE id=?", (effect, category_id))
        await audit(c, ctx.agent_id, "board.category.effect", category_id, {"effect": effect})


async def change_entry(
    db: Database,
    ctx: AuthContext,
    category_id: str,
    op: Literal["add", "remove"],
    entry: str,
    now: datetime,
) -> int:
    """One entry more or less, worked out inside the write. A built-in list is checked as the present page checks it
    (hub/console/board_view.py). Answers how many are on the list."""
    from hub.console import board_view  # not at import: the console imports the whole board

    await _him(db, ctx, "category.entries")
    async with db.write() as c:
        row = await _category(c, category_id)
        builtin = row["builtin"]
        key = BUILTIN_KEYS[builtin] if builtin else ""
        had = list(_listed(await _state(c, key) if builtin else row["entries"]))
        if op == "remove":
            kept = [v for v in had if v != entry]
        else:
            one = _text(entry, ENTRY_MAX if not builtin else 254, "an entry")
            if builtin:
                kept = board_view.check_list(builtin, "\n".join([*had, one]))
            else:
                kept = had if any(same_name(v) == same_name(one) for v in had) else [*had, one]
            if len(kept) > MAX_ENTRIES:
                raise HubError(422, f"at most {MAX_ENTRIES} entries")
        if builtin:
            await _put(c, key, json.dumps(kept), now, ctx.agent_id)
        else:
            await c.execute(
                "UPDATE board_categories SET entries=? WHERE id=?", (json.dumps(kept), category_id)
            )
        await audit(c, ctx.agent_id, "board.category.entries", category_id, {"entries": len(kept)})
    return len(kept)
