"""CHAT-NAMES (item 32): a chat behind a shared connector asks for a name of its own; the owner answers with one tap.

The chat says `register_self(name, purpose)`. The hub keeps a request and writes NOTHING on the connector. "Yes, for now" makes (or
brings back) a persona of that connector (hub/agents/personas.py) that ends after FOR_NOW without a call; "Yes, keep" makes one that
stays; "No" holds for a day. Only the owner answers (the console and the admin API), unless HUB_CHAT_NAMES=self, which nobody has
chosen. A request is not a right: until the yes, the name does nothing."""

from __future__ import annotations

import json
import logging
from typing import Any

from hub.agents import chat_ties as ties
from hub.agents import door as door_mod
from hub.agents import personas
from hub.agents import service as agents
from hub.agents.label import owner_label
from hub.auth import scopes as sc
from hub.auth.audit import audit
from hub.auth.deps import AuthContext
from hub.auth.tokens import in_seconds
from hub.console import timefmt
from hub.db.conn import Database
from hub.db.util import new_id, now

log = logging.getLogger("hub")
OFF, ASK, SELF = "off", "ask", "self"
MODE = ASK
WAITING_PER_DOOR = 3
NO_HOLDS_S = 86400
PER_DAY = 6  # names one connector may ask for in a day: a looping chat cannot ring him on and on
LAPSES_S = 7 * 86400
ANSWERS = ("yes", "keep", "no")


def configure(mode: str) -> None:
    global MODE
    MODE = mode if mode in (OFF, ASK, SELF) else OFF


def on() -> bool:
    return personas.ON and MODE != OFF


async def shared(db: Database, door: AuthContext) -> bool:
    """Is this call's own identity a connector that any chat of the account may be speaking through? Also before its first name;
    never one agent's own address (/a/<slug>/) that has no names behind it."""
    if (
        door.door_id
        or door.parent_id
        or door.tier not in personas.DOOR_TIERS
        or door.kind not in personas.DOOR_KINDS
    ):
        return False
    if await personas.shared_door(db, door.agent_id):
        return True
    rows = await db.fetchall("SELECT slug FROM cloud_slots WHERE agent_id=?", (door.agent_id,))
    return not any(f"/a/{r['slug']}/" in (door.audience or "") for r in rows)


def _clean(text: str | None) -> str:
    return " ".join("".join(c for c in (text or "") if c.isprintable()).split())[:200]


def asked(name: str | None, purpose: str | None) -> tuple[str, str]:
    """(name, purpose) as meant. An app with an old tool list does not know `name`: then "legion: sets up the laptop"."""
    name, purpose = (name or "").strip().lower(), _clean(purpose)
    if not name:
        head, colon, rest = purpose.partition(":")
        if colon and personas.NAME.fullmatch(head.strip().lower()):
            name, purpose = head.strip().lower(), rest.strip()
    return name, purpose


HOW = (  # every request is a question to him: an ordinary chat must not ask for one
    "You need no name for a question or a short task: then do not ask for one. Only when other agents must be able to reach this "
    'chat, or its work goes on for days: to get a name of your own, call register_self(name="<a short name>", purpose="<one line about this chat>"), or with no such '
    'tool send the name you want to Ayman with send(to_agent="ayman"). If your app does not offer `name`, start the purpose of '
    'register_self with it ("legion: sets up the laptop"), or ask with send as above.'
)


def _line(name: str) -> str:
    return f'pass {personas.PARAM}: "{name}" on every Agent Hub call'


async def lapse(db: Database) -> None:
    old = "SELECT 1 FROM persona_requests WHERE state='waiting' AND created_at<=? LIMIT 1"
    if (
        await db.fetchone(old, (in_seconds(-LAPSES_S),)) is None
    ):  # asked every half minute: no write turn for nothing
        return
    async with db.write() as c:
        await c.execute(
            "UPDATE persona_requests SET state='lapsed', decided_at=? WHERE state='waiting' AND created_at<=?",
            (now(), in_seconds(-LAPSES_S)),
        )


async def last(db: Database, door_id: str, name: str) -> Any:
    """The newest request for this name from this connector, or None."""
    return await db.fetchone(
        "SELECT id, state, created_at, decided_at FROM persona_requests WHERE door_id=? AND name=? ORDER BY created_at DESC, id DESC LIMIT 1",
        (door_id, name),
    )


async def ask(
    db: Database, door: AuthContext, name: str | None, purpose: str | None
) -> dict[str, Any]:
    """What `register_self` answers a chat that has no name. Writes a request at most; never anything on the connector."""
    if not on():
        raise personas.PersonaError(
            403,
            "names_off",
            "nothing was done: a chat on this connector gets a name only from Ayman",
        )
    name, purpose = asked(name, purpose)
    if not name or not purpose:
        return {"named": False, "how": HOW}
    if not personas.NAME.fullmatch(name):
        raise personas.PersonaError(
            422, "invalid_name", "the name is 2-40 of a-z, 0-9 and dashes, starting with a letter"
        )
    await lapse(db)
    mine = await db.fetchone(
        "SELECT p.revoked_at AS gone, a.revoked_at, a.expires_at FROM personas p JOIN agents a ON a.id=p.agent_id"
        " WHERE p.agent_id=? AND p.door_id=?",
        (name, door.agent_id),
    )
    if mine and not (
        mine["gone"] or mine["revoked_at"] or (mine["expires_at"] and mine["expires_at"] <= now())
    ):
        return {
            "named": True,
            "name": name,
            "next": f"That name exists here. If this chat is {name}, {_line(name)}. If not, ask for another.",
        }
    before = await last(db, door.agent_id, name)
    if before and before["state"] == "waiting":
        return _waits(name)
    if before and before["state"] == "no" and before["decided_at"] > in_seconds(-NO_HOLDS_S):
        raise personas.PersonaError(
            403,
            "said_no",
            f"Ayman said no to `{name}` today: nothing was done. Do not ask again today",
        )
    async with db.write() as c:
        if not mine and (await agents._exists(c, name) or await agents.name_clash(c, name, name) is not None or await door_mod.clash(c, name) is not None):  # noqa: SLF001  # fmt: skip
            raise personas.PersonaError(
                409,
                "name_taken",
                "that name reads like an agent that already exists: choose another",
            )
        async with c.execute("SELECT 1 FROM persona_requests WHERE name=? AND door_id<>? AND state='waiting'", (name, door.agent_id)) as cur:  # fmt: skip
            if await cur.fetchone():
                raise personas.PersonaError(
                    409, "name_taken", "that name is asked for already: choose another"
                )
        async with c.execute("SELECT COUNT(*) AS n FROM persona_requests WHERE door_id=? AND state='waiting'", (door.agent_id,)) as cur:  # fmt: skip
            row = await cur.fetchone()
        assert row is not None
        if row["n"] >= WAITING_PER_DOOR:
            raise personas.PersonaError(429, "too_many_waiting", f"{WAITING_PER_DOOR} names of this connector already wait for Ayman: nothing was done")  # fmt: skip
        async with c.execute("SELECT COUNT(*) AS n FROM persona_requests WHERE door_id=? AND created_at>?", (door.agent_id, in_seconds(-86400))) as cur:  # fmt: skip
            today = await cur.fetchone()
        assert today is not None
        if today["n"] >= PER_DAY:
            raise personas.PersonaError(429, "too_many_today", f"this connector asked for {PER_DAY} names within a day: nothing was done. Ask again tomorrow")  # fmt: skip
        ident = new_id()
        await c.execute(
            "INSERT OR IGNORE INTO persona_requests(id, name, door_id, purpose, state, created_at, tie)"
            " VALUES (?,?,?,?,'waiting',?,?)",
            (ident, name, door.agent_id, purpose, now(), ties.current.get()),
        )
        await audit(c, door.agent_id, "persona.request", name, {"door": door.agent_id})
    # a name he took away himself never comes back by itself: only one never used here, or one that ended by its own end date
    ran_out = (
        mine is not None
        and not mine["gone"]
        and mine["expires_at"]
        and mine["expires_at"] <= (mine["revoked_at"] or now())
    )
    if MODE == SELF and (mine is None or ran_out):
        await decide(db, "hub:self", ident, "yes")
        return {"named": True, "name": name, "next": f"You are `{name}` now: {_line(name)}."}
    return _waits(name)


def _waits(name: str) -> dict[str, Any]:
    return {
        "named": False,
        "waiting": name,
        "next": f"Waits for Ayman's one tap. No need to ask again: when he said yes, {_line(name)}.",
    }


async def waiting(db: Database) -> list[dict[str, Any]]:
    """What waits for the owner's tap, oldest first (the console, the admin API, his Home)."""
    await lapse(db)
    rows = await db.fetchall(
        "SELECT r.id, r.name, r.door_id, r.purpose, r.created_at, a.display_name AS door_name,"
        " COALESCE(p.revoked_at, n.revoked_at, CASE WHEN n.expires_at <= ? THEN n.expires_at END) AS used_until"
        " FROM persona_requests r JOIN agents a ON a.id=r.door_id"
        " LEFT JOIN personas p ON p.agent_id=r.name AND p.door_id=r.door_id LEFT JOIN agents n ON n.id=p.agent_id"
        " WHERE r.state='waiting' AND a.revoked_at IS NULL ORDER BY r.created_at, r.id",
        (now(),),
    )
    return [
        {
            **{k: r[k] for k in ("id", "name", "door_id", "purpose", "created_at")},
            "door_label": owner_label(r["door_id"], r["door_name"]),
            # with a yes the chat gets that name's history: he is told
            "used_before": f"used before, until {timefmt.d12(r['used_until'])}"
            if r["used_until"]
            else "",
        }
        for r in rows
    ]


async def decide(db: Database, actor: str, request_id: str, answer: str) -> dict[str, Any]:
    """The owner's tap: "yes" (for now), "keep" or "no". A request is answered once."""
    if answer not in ANSWERS:
        raise personas.PersonaError(
            422, "invalid_answer", f"answer with one of {', '.join(ANSWERS)}"
        )
    await lapse(db)
    row = await db.fetchone(
        "SELECT name, door_id, purpose, state, tie FROM persona_requests WHERE id=?", (request_id,)
    )
    if row is None:
        raise personas.PersonaError(404, "not_found", "no such request")
    if row["state"] != "waiting":
        raise personas.PersonaError(
            409, "answered", f"this request is no longer waiting ({row['state']})"
        )
    name, door_id = row["name"], row["door_id"]
    # the request is taken first, so of two taps at once only one does anything: never a name made and a "no" recorded
    async with db.write() as c:
        cur = await c.execute(
            "UPDATE persona_requests SET state=?, decided_at=?, decided_by=? WHERE id=? AND state='waiting'",
            (answer, now(), actor, request_id),
        )
        if cur.rowcount != 1:
            raise personas.PersonaError(409, "answered", "this request is no longer waiting")
    if answer != "no":
        ends = None if answer == "keep" else in_seconds(personas.FOR_NOW_S)
        try:
            await _name(db, actor, name, door_id, row["purpose"], ends)
        except (
            BaseException
        ):  # nothing was made: the request waits again, so he can still answer it
            async with db.write() as c:
                await c.execute(
                    "UPDATE OR IGNORE persona_requests SET state='waiting', decided_at=NULL, decided_by=NULL WHERE id=?",
                    (request_id,),
                )
            raise
        if row["tie"]:  # CHAT-TIES: the conversation that asked carries the name it was given
            try:
                await ties.bind(db, door_id, row["tie"], name)
            except (
                Exception
            ):  # the name is made and his yes stands: the chat passes it, and is noted then
                log.exception("could not tie a conversation to its name", extra={"agent_id": name})
    async with db.write() as c:
        await audit(c, actor, f"persona.request_{answer}", name, {"door": door_id})
    return {"id": request_id, "name": name, "door": door_id, "answer": answer}


async def _name(
    db: Database, actor: str, name: str, door_id: str, purpose: str, ends: str | None
) -> None:
    """Make the persona, or bring back the one this connector had: never a second one for a name."""
    had = await db.fetchone(
        "SELECT 1 FROM personas WHERE agent_id=? AND door_id=?", (name, door_id)
    )
    if not had:
        await personas.create(db, actor, name, door_id, purpose)
    async with db.write() as c:
        async with c.execute(
            "SELECT scopes FROM agents WHERE id=? AND revoked_at IS NULL", (door_id,)
        ) as cur:
            door = await cur.fetchone()
        if door is None:
            raise personas.PersonaError(422, "not_a_door", "that connector is gone")
        if had:
            async with c.execute(
                "SELECT 1 FROM personas k JOIN agents a ON a.id=k.agent_id WHERE k.agent_id=? AND k.revoked_at IS NULL"
                " AND a.revoked_at IS NULL AND (a.expires_at IS NULL OR a.expires_at > ?)",
                (name, now()),
            ) as cur:
                if (
                    await cur.fetchone()
                ):  # what he gave it stays as it is: no new words, no end date
                    raise personas.PersonaError(
                        409, "name_alive", f"`{name}` is in use already: nothing was changed"
                    )
            from hub.trust import service as trust  # here: trust is built on much of the hub

            await trust.drop_speaker(c, name, actor)
            await agents.join_seeded(
                c, name, now()
            )  # the end took it out of every room (hub/delivery/reaper.py)
            held = sorted(set(json.loads(door["scopes"])) - sc.NEVER_DELEGATED)
            await c.execute(
                "UPDATE agents SET revoked_at=NULL, scopes=?, purpose=? WHERE id=?",
                (json.dumps(held), purpose, name),
            )
            await c.execute("UPDATE personas SET revoked_at=NULL WHERE agent_id=?", (name,))
            # before decide() ties the asking chat's id to the name
            await personas.forget_ties(c, name)
            await audit(c, actor, "persona.revive", name, {"door": door_id})
        await c.execute("UPDATE agents SET expires_at=? WHERE id=?", (ends, name))
