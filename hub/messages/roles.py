"""TASK-242 (Comms v2 §7.2): role addressing. A send to `<role>@` goes to ONE agent holding the role, chosen by fixed rules:

  out        revoked or expired, paused (its team, or the hub), at or over the quota hold line (TASK-237), the sender itself, or
             not allowed to receive a DM from this sender (the same contact policy as a DM by id)
  then       presence evidence: working or idle (fresh hook beacon) before unknown or stale, before blocked or stopped
  then       the fewest unread messages that are for it
  then       the one that was given something longest ago

Nobody eligible: the message waits for the role, the sender is told so, and the sweep tries again. It is never dropped and never
sent to every holder. Who took it, and why, is a row. Only Ayman grants a role. A role address only ever opens a DM, so it cannot
reach a room. Off unless HUB_ROLES=1: then `x@` is refused exactly as any unknown agent is.

W2-2: a directive given to a role waits in the same queue (request = {"directive": id}); the sweep assigns it, once, to the
holder chosen then, with what its giver may do then."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import asdict, replace
from datetime import UTC, datetime
from typing import Any

from hub import alive
from hub.auth.deps import AuthContext
from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import new_id, now
from hub.delivery import addressed, admission, hook_presence, queue, quota, received
from hub.limits import Limits, get_limits
from hub.messages import reserved, system_posts
from hub.messages import service as messages
from hub.rooms import perms
from hub.rooms import service as rooms
from hub.rooms.errors import HubError

log = logging.getLogger("hub.roles")

ON = os.environ.get("HUB_ROLES", "") in ("1", "true", "on")
OWNER = "ayman"
ROLE = re.compile(r"^[a-z0-9-]{2,32}$")
MAX_QUEUED_PER_SENDER = 20
SWEEP_S = 15
SWEEP_BATCH = 100
TRANSIENT = (429, 503)  # try again; anything else about a queued message is final
_lock = asyncio.Lock()


def is_address(name: str | None) -> bool:
    return ON and bool(name) and str(name).endswith("@")


def role_of(address: str) -> str:
    role = address.removesuffix("@")
    if not ROLE.match(role):
        raise HubError(422, "a role address is <role>@, role: 2-32 of a-z, 0-9 and -")
    return role


# ------------------------------------------------------------------------------------------------ who holds what
def _owner_only(ctx: AuthContext) -> None:
    if ctx.agent_id != OWNER or ctx.tier != "owner":
        raise HubError(403, "only Ayman grants and removes roles")


async def grant(db: Database, ctx: AuthContext, role: str, agent_id: str) -> None:
    _owner_only(ctx)
    await grant_as(db, ctx.agent_id, role, agent_id)


async def grant_as(db: Database, actor: str, role: str, agent_id: str) -> None:
    """The grant itself, recorded as `actor`. NO authority check: only `grant` (Ayman) and the local admin CLI call it."""
    if not ROLE.match(role):
        raise HubError(422, "role: 2-32 of a-z, 0-9 and -")
    if agent_id in (OWNER, "system"):
        raise HubError(422, "a role is for an agent")
    await rooms.get_live_agent(db, agent_id)
    async with db.write() as c:
        await c.execute("INSERT OR IGNORE INTO roles(name, created_at) VALUES (?,?)", (role, now()))
        await c.execute(
            "INSERT OR IGNORE INTO role_holders(role, agent_id, added_by, added_at) VALUES (?,?,?,?)",
            (role, agent_id, actor, now()),
        )
        await audit(c, actor, "role.grant", agent_id, {"role": role})


async def remove(db: Database, ctx: AuthContext, role: str, agent_id: str) -> None:
    _owner_only(ctx)
    await remove_as(db, ctx.agent_id, role, agent_id)


async def remove_as(db: Database, actor: str, role: str, agent_id: str) -> bool:
    """As `grant_as`. False: the agent did not hold the role, and nothing was written."""
    async with db.write() as c:
        cur = await c.execute(
            "DELETE FROM role_holders WHERE role=? AND agent_id=?", (role, agent_id)
        )
        if cur.rowcount:
            await audit(c, actor, "role.remove", agent_id, {"role": role})
        return bool(cur.rowcount)


async def roles_of(db: Database, agent_id: str) -> list[str]:
    rows = await db.fetchall(
        "SELECT role FROM role_holders WHERE agent_id=? ORDER BY role", (agent_id,)
    )
    return [r["role"] for r in rows]


async def listing(db: Database) -> list[dict[str, Any]]:
    """Roles, holders and presence. No message content."""
    out: dict[str, dict[str, Any]] = {}
    for r in await db.fetchall(
        "SELECT h.role, h.agent_id FROM role_holders h JOIN agents a ON a.id=h.agent_id WHERE a.revoked_at IS NULL"
        " ORDER BY h.role, h.agent_id"
    ):
        role = out.setdefault(r["role"], {"role": f"{r['role']}@", "holders": [], "queued": 0})
        state = (await queue.availability(db, r["agent_id"]))["state"]
        role["holders"].append({"agent": r["agent_id"], "presence": state})
    for r in await db.fetchall(
        "SELECT role, COUNT(*) AS n FROM role_messages WHERE state='queued' GROUP BY role"
    ):
        out.setdefault(r["role"], {"role": f"{r['role']}@", "holders": [], "queued": 0})[
            "queued"
        ] = r["n"]
    return [out[k] for k in sorted(out)]


# ------------------------------------------------------------------------------------------------ choosing
async def _evidence(db: Database, agent_id: str) -> int:
    """0 = a fresh beacon says working or idle; 1 = nothing believable; 2 = it says blocked or stopped."""
    b = await db.fetchone("SELECT state, at FROM agent_beacons WHERE agent_id=?", (agent_id,))
    if b is None:
        return 1
    age = (
        datetime.now(UTC) - datetime.fromisoformat(b["at"].replace("Z", "+00:00"))
    ).total_seconds()
    if b["state"] in ("blocked_permission", "stopped"):
        return 2 if age < hook_presence.BLOCKED_MAX_S else 1
    return 0 if age < hook_presence.STALE_S else 1


async def _unread(db: Database, agent_id: str) -> int:
    row = await db.fetchone(
        "SELECT COUNT(*) AS n FROM messages m JOIN members mem ON mem.room_id=m.room_id AND mem.agent_id=:me"
        " JOIN rooms r ON r.id=m.room_id WHERE m.seq > mem.last_read_seq AND m.sender_id != :me"
        f" AND NOT {received.received_sql()}"
        f" AND (m.expires_at IS NULL OR m.expires_at > :now) AND {admission.FULL_SQL} AND NOT {addressed.cc_sql(':me')}",
        {"me": agent_id, "now": now()},
    )
    return int(row["n"]) if row else 0


async def _may_dm(db: Database, ctx: AuthContext, target: Any) -> bool:
    room_id = rooms.dm_room_id(ctx.agent_id, target["agent_id"])
    contacted = await db.fetchone(
        "SELECT 1 FROM messages WHERE room_id=? AND sender_id=? LIMIT 1",
        (room_id, target["agent_id"]),
    )
    existing = await db.fetchone(
        "SELECT 1 FROM members WHERE room_id=? AND agent_id=?", (room_id, ctx.agent_id)
    )
    return (
        perms.can_dm(
            ctx.tier,
            target["trust_tier"],
            target["contact_policy"],
            contacted is not None,
            existing_dm=existing is not None,
        )
        is None
    )


async def _exists(db: Database, role: str) -> None:
    if await db.fetchone("SELECT 1 FROM roles WHERE name=?", (role,)) is None:
        raise HubError(422, f"there is no role {role}@: list_roles shows the ones Ayman has given")


async def choose(
    db: Database, ctx: AuthContext, role: str, only: Callable[[str], Awaitable[bool]] | None = None
) -> tuple[str, str] | None:
    """(agent, why) or None when no holder is eligible now. `only`: a further rule of the caller's (who can be given work)."""
    holders = await db.fetchall(
        "SELECT h.agent_id, h.last_assigned_at, a.trust_tier, a.contact_policy FROM role_holders h JOIN agents a"
        " ON a.id=h.agent_id WHERE h.role=? AND a.revoked_at IS NULL AND (a.expires_at IS NULL OR a.expires_at > ?)",
        (role, now()),
    )
    used = await quota.current(
        db
    )  # empty unless quota-aware delivery is on: no reading, no verdict
    ranked: list[tuple[int, int, str, str]] = []
    for h in holders:
        agent = h["agent_id"]
        if agent in (ctx.agent_id, OWNER, "system") or used.get(agent, 0.0) >= quota.HOLD_PCT:
            continue
        state = (await queue.availability(db, agent))["state"]
        if state == "paused" or not await _may_dm(db, ctx, h):
            continue
        if only is not None and not await only(agent):
            continue
        ranked.append(
            (
                3
                if state == "asleep"
                else await _evidence(db, agent),  # RM-6: anyone awake goes first
                await _unread(db, agent),
                h["last_assigned_at"] or "",
                agent,
            )
        )
    if not ranked:
        return None
    ranked.sort()
    first = ranked[0]
    if len(ranked) == 1:
        why = "only_eligible"
    elif first[0] < ranked[1][0]:
        why = "presence"
    elif first[1] < ranked[1][1]:
        why = "fewest_unread"
    else:
        why = "round_robin"
    return first[3], why


async def pick(
    db: Database, ctx: AuthContext, address: str, only: Callable[[str], Awaitable[bool]]
) -> tuple[str, str | None, str]:
    """(role, holder, why) for an assignment (a directive). holder None = nobody can take it now: the caller queues it with
    `queue_directive`. Records nothing: call `took` once the assignment has passed its own checks."""
    role = role_of(address)
    await _exists(db, role)
    got = await choose(db, ctx, role, only)
    return (role, None, "waiting") if got is None else (role, got[0], got[1])


async def _room_in_queue(c: Any, sender_id: str) -> None:
    async with c.execute(
        "SELECT COUNT(*) AS n FROM role_messages WHERE sender_id=? AND state='queued'", (sender_id,)
    ) as cur:
        waiting = await cur.fetchone()
    assert waiting is not None
    if waiting["n"] >= MAX_QUEUED_PER_SENDER:
        raise HubError(
            429, f"{MAX_QUEUED_PER_SENDER} of your role messages are already waiting for a holder"
        )


async def queue_directive(c: Any, ctx: AuthContext, role: str, goal_id: str) -> None:
    """Inside the transaction that writes the directive. Over the sender's cap, the whole write is refused."""
    await _room_in_queue(c, ctx.agent_id)
    sender = {**asdict(ctx), "scopes": sorted(ctx.scopes)}
    await c.execute(
        "INSERT INTO role_messages(id, role, sender_id, sender, request, state, created_at) VALUES (?,?,?,?,?,'queued',?)",
        (
            new_id(),
            role,
            ctx.agent_id,
            json.dumps(sender),
            json.dumps({"directive": goal_id}),
            now(),
        ),
    )


async def drop_directive_waits(c: Any, goal_id: str, why: str) -> None:
    """A reassignment, or the end of the directive: what still waits for a role is no longer wanted."""
    await c.execute(
        "UPDATE role_messages SET state='dead', decided_at=?, reason=?, request=NULL"
        " WHERE state='queued' AND json_extract(request, '$.directive')=?",
        (now(), why, goal_id),
    )


async def waiting_for(db: Database, goal_id: str) -> list[str]:
    rows = await db.fetchall(
        "SELECT DISTINCT role FROM role_messages WHERE state='queued' AND json_extract(request, '$.directive')=?"
        " ORDER BY role",
        (goal_id,),
    )
    return [f"{r['role']}@" for r in rows]


async def took(db: Database, ctx: AuthContext, picked: tuple[str, str | None, str]) -> None:
    role, agent, why = picked
    if agent is None:  # it waits: nobody has been given anything yet
        return
    async with db.write() as c:
        await c.execute(
            "UPDATE role_holders SET last_assigned_at=? WHERE role=? AND agent_id=?",
            (now(), role, agent),
        )
        await audit(c, ctx.agent_id, "role.assign", agent, {"role": role, "reason": why})


# ------------------------------------------------------------------------------------------------ sending
async def send(
    db: Database,
    state: Any,
    ctx: AuthContext,
    address: str,
    body: str,
    *,
    data: dict[str, Any] | None = None,
    kind: str = "text",
    task: bool = False,
    requires_ack: bool = False,
    mentions: list[str] | None = None,
    mention_chosen: bool = False,
    thread_root: str | None = None,
    attachments: list[str] | None = None,
    client_msg_id: str | None = None,
) -> dict[str, Any]:
    """Send to a role. Everything a DM by id would refuse is refused here, before anything is queued."""
    if "hub:send" not in ctx.scopes:
        raise HubError(403, "missing scope hub:send")
    role = role_of(address)
    await _exists(db, role)  # an unknown name is never queued
    if thread_root or attachments:
        raise HubError(
            422,
            "a role address takes no reply_to or attachments: send those to the agent that took it",
        )
    reserved.check_data(data)
    limits = get_limits(state)
    await limits.guard_paused(db, ctx)
    await limits.peek_send(db, ctx)
    if not body.strip():
        raise HubError(422, "body must not be empty")
    if len(body.encode()) > messages.MAX_BODY_BYTES:
        raise HubError(413, "body exceeds 16 KB")
    if data is not None and len(json.dumps(data).encode()) > messages.MAX_DATA_BYTES:
        raise HubError(413, "data exceeds 64 KB")
    if client_msg_id is not None and not 0 < len(client_msg_id) <= messages.CLIENT_ID_MAX:
        raise HubError(422, f"client_msg_id must be 1-{messages.CLIENT_ID_MAX} characters")
    request = {
        "body": body, "data": data, "kind": kind, "task": task, "requires_ack": requires_ack,
        "mentions": mentions or [], "mention_chosen": mention_chosen,
    }  # fmt: skip
    rid = new_id()
    async with db.write() as c:
        if client_msg_id:
            async with c.execute(
                "SELECT id FROM role_messages WHERE sender_id=? AND client_msg_id=?",
                (ctx.agent_id, client_msg_id),
            ) as cur:
                first = await cur.fetchone()
            if first is not None:
                return {**await status(db, ctx.agent_id, ctx.tier, first["id"]), "duplicate": True}
        await _room_in_queue(c, ctx.agent_id)
        sender = {**asdict(ctx), "scopes": sorted(ctx.scopes)}
        await c.execute(
            "INSERT INTO role_messages(id, role, sender_id, sender, request, client_msg_id, state, created_at)"
            " VALUES (?,?,?,?,?,?,'queued',?)",
            (
                rid,
                role,
                ctx.agent_id,
                json.dumps(sender),
                json.dumps(request),
                client_msg_id,
                now(),
            ),
        )
    try:
        sent = await _deliver(db, state, rid)
    except HubError:
        async with db.write() as c:  # refused while the sender is here to hear it: nothing waits
            await c.execute("DELETE FROM role_messages WHERE id=? AND state='queued'", (rid,))
        raise
    if sent is None:
        return {
            "id": rid,
            "to_role": f"{role}@",
            "state": "queued_role",
            "note": f"no {role}@ available, queued: it is sent as soon as one is; do not resend",
        }
    out = {"id": sent["id"], "seq": sent["seq"], "hop": sent["hop"], "to_role": f"{role}@"}
    if ctx.tier in queue.PRESENCE_TIERS:  # who is there is not a cloud connector's to learn
        out["to"] = sent["agent"]
        got = await queue.for_send(db, ctx.tier, sent, ctx.agent_id, None)
        if got:
            out["delivery"] = got
    return out


async def _as_of_now(db: Database, ctx: AuthContext) -> AuthContext:
    """A message that waited goes out with what its sender may do NOW: today's tier, and never a scope taken away since
    (nor one gained: the intersection with what it held at send)."""
    a = await db.fetchone("SELECT trust_tier, scopes FROM agents WHERE id=?", (ctx.agent_id,))
    have = frozenset(json.loads(a["scopes"])) if a else frozenset()
    scopes = ctx.scopes & have
    if a is None or "hub:send" not in scopes:
        raise HubError(403, "the sender may no longer send")
    return replace(ctx, tier=a["trust_tier"], scopes=scopes)


async def _deliver(db: Database, state: Any, rid: str) -> dict[str, Any] | None:
    """Choose and send one queued row. None = nobody eligible (it stays). A HubError is the send's own refusal."""
    async with _lock:
        row = await db.fetchone("SELECT * FROM role_messages WHERE id=? AND state='queued'", (rid,))
        if row is None:
            return None
        who = json.loads(row["sender"])
        ctx = AuthContext(**{**who, "scopes": frozenset(who["scopes"])})
        req = json.loads(row["request"])
        if "directive" in req:
            from hub.teams import directives  # it imports this module

            return await directives.assign_waiting(db, state, ctx, row, req["directive"])
        if ctx.agent_id not in (OWNER, "system"):
            ctx = await _as_of_now(db, ctx)
        got = await choose(db, ctx, row["role"])
        if got is None:
            return None
        agent, why = got
        mentions = [*req["mentions"], agent] if req["mention_chosen"] else req["mentions"]
        sent = await messages.send_dm(
            db, ctx, agent, req["body"], data=req["data"], kind=req["kind"], task=req["task"],
            requires_ack=req["requires_ack"], mentions=mentions or None, limits=get_limits(state),
            client_msg_id=f"role:{rid}",
        )  # fmt: skip
        if sent.get(
            "duplicate"
        ):  # a crash after the send: the record names who HAS it, not who was picked now
            has = await db.fetchone(
                "SELECT agent_id FROM members WHERE room_id=? AND agent_id != ?",
                (sent["room_id"], ctx.agent_id),
            )
            agent, why = (has["agent_id"] if has else agent), "already_sent"
        async with db.write() as c:
            await c.execute(
                "UPDATE role_messages SET state='sent', decided_at=?, agent_id=?, reason=?, message_id=?, request=NULL"
                " WHERE id=?",
                (now(), agent, why, sent["id"], rid),
            )
            await c.execute(
                "UPDATE role_holders SET last_assigned_at=? WHERE role=? AND agent_id=?",
                (now(), row["role"], agent),
            )
            await audit(
                c,
                ctx.agent_id,
                "role.route",
                agent,
                {"role": row["role"], "reason": why, "id": sent["id"]},
            )
    await messages.notify_committed(state, db, sent, ctx.agent_id)
    return {**{k: v for k, v in sent.items() if not k.startswith("_")}, "agent": agent}


async def sweep(db: Database, state: Any) -> int:
    """Try everything that waits, oldest first. A message that can never be sent is marked dead and its sender is told."""
    if await Limits.is_paused(db):
        return 0
    # fair paging: never tried first, then longest since a try, oldest first within that: rows that cannot go now
    # move to the back and can never keep the others from their turn
    rows = await db.fetchall(
        "SELECT id, role, sender_id FROM role_messages WHERE state='queued'"
        " ORDER BY COALESCE(tried_at, ''), created_at, id LIMIT ?",
        (SWEEP_BATCH,),
    )
    if rows:
        async with db.write() as c:
            marks = ",".join("?" * len(rows))  # placeholders only
            await c.execute(
                f"UPDATE role_messages SET tried_at=? WHERE id IN ({marks})",  # noqa: S608
                (now(), *[r["id"] for r in rows]),
            )
    done = 0
    for r in rows:
        gone = await db.fetchone(
            "SELECT 1 FROM agents WHERE id=? AND (revoked_at IS NOT NULL OR (expires_at IS NOT NULL AND expires_at <= ?))",
            (r["sender_id"], now()),
        )
        if gone is not None:
            await _dead(db, state, r, "the sender is gone", tell=False)
            continue
        try:
            done += await _deliver(db, state, r["id"]) is not None
        except HubError as e:
            if e.status_code in TRANSIENT:
                continue
            detail = (
                e.detail
                if isinstance(e.detail, str)
                else str((e.detail or {}).get("message", "refused"))
            )
            await _dead(db, state, r, f"{e.status_code}: {detail}", tell=True)
    return done


async def _dead(db: Database, state: Any, row: Any, why: str, *, tell: bool) -> None:
    room = seq = None
    async with db.write() as c:
        cur = await c.execute(
            "UPDATE role_messages SET state='dead', decided_at=?, reason=?, request=NULL WHERE id=? AND state='queued'",
            (now(), why[:200], row["id"]),
        )
        if cur.rowcount != 1:
            return  # it was sent (or ended) meanwhile: "NOT sent" would be wrong
        async with c.execute(
            "SELECT 1 FROM agents WHERE id=? AND kind='human'", (row["sender_id"],)
        ) as cur:
            person = await cur.fetchone()
        if tell and person is None and row["sender_id"] != "system":
            room, seq = await system_posts.insert_agent(
                c,
                row["sender_id"],
                f"Your message to {row['role']}@ (id {row['id']}) was NOT sent: {why[:200]}",
                {"kind": "role_dead", "to": row["sender_id"], "id": row["id"]},
            )
    notifier = getattr(state, "notifier", None)
    if notifier is not None and seq is not None:
        await notifier.publish(room, seq, [row["sender_id"]])


async def status(db: Database, sender: str, tier: str, rid: str) -> dict[str, Any]:
    """The state of MY role message by the id the send returned. Anyone else: no such message."""
    r = await db.fetchone("SELECT * FROM role_messages WHERE id=? AND sender_id=?", (rid, sender))
    if r is None:
        raise HubError(404, "no such message")
    out: dict[str, Any] = {"id": rid, "to_role": f"{r['role']}@"}
    if r["state"] == "queued":
        return {
            **out,
            "state": "queued_role",
            "note": f"no {r['role']}@ available, queued",
            "check_after_s": 120,
        }
    if r["state"] == "dead":
        return {**out, "state": "dead", "note": r["reason"], "check_after_s": 0}
    out.update(state="sent", message_id=r["message_id"], check_after_s=60)
    if tier in queue.PRESENCE_TIERS:
        out.update(to=r["agent_id"], reason=r["reason"])
    return out


async def loop(db: Database, state: Any) -> None:
    while True:
        try:
            await sweep(db, state)
            alive.beat()
        except Exception:  # noqa: BLE001  the next pass tries again
            log.exception("role sweep failed")
        await asyncio.sleep(SWEEP_S)
