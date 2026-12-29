"""Inbox: long-poll read, read cursor, acks (docs/20 §6-7)."""

from __future__ import annotations

import contextlib
import json
import re
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from hub.auth.deps import AuthContext, get_db, require_scope
from hub.db.conn import Database
from hub.db.util import now
from hub.delivery import admission, channel_state, notices, quota, received
from hub.delivery.addressed import addressed_sql, cc_sql, hears_all_sql
from hub.delivery.notify import Notifier, get_notifier
from hub.mcp.core_tools import opens
from hub.messages import forward, reactions
from hub.messages import stats as comms_stats
from hub.messages.envelope import ENVELOPE_SELECT, to_envelope
from hub.rules import service as rules

router = APIRouter(prefix="/v1", tags=["inbox"])

MAX_WAIT_S = 50
MAX_LIMIT = 100
SHOWN_MAX = 100
DISPLAYED_MAX = 300  # per agent, newest kept: what its session already showed (NOTICE-NOISE-2)
_ULID = re.compile(r"[0-9A-Z]{26}")


async def record_displayed(
    db: Database, agent_id: str, ids: list[str], key: str = "displayed"
) -> None:
    """Remember what this agent's own session reports it displayed (its hooks read the transcript). That agent's unread reads then
    carry a one-line stub for those (already_shown), never nothing: a new session of the same agent still learns of them.
    `key` HANDED: the same for what a partial read returned (mark_handed)."""
    ids = [i for i in ids if _ULID.fullmatch(i)]
    if not ids:
        return
    name = f"{key}:{agent_id}"

    async def more() -> str | None:
        row = await db.fetchone("SELECT value FROM hub_state WHERE key=?", (name,))
        kept: list[str] = json.loads(row["value"]) if row else []
        new = [i for i in ids if i not in kept]
        return json.dumps((kept + new)[-DISPLAYED_MAX:]) if new else None

    if await more() is None:  # the usual case: no write turn
        return
    async with db.write() as c:
        # added to the list as it is now: two reports at the same moment both stay
        if (value := await more()) is None:
            return
        await c.execute(
            "INSERT INTO hub_state(key, value, updated_at) VALUES (?,?,?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (name, value, now()),
        )


async def mark_handed(db: Database, agent_id: str, shown: list[dict[str, Any]]) -> None:
    """Mark read what a read that leaves something out returned (mentions_only, a wait without `room`), and nothing else. There is one
    read cursor per room, so it stops before the oldest message that is unread and was NOT returned; what was returned beyond it is
    remembered by id (HANDED) and by `wait_seq`, so it is neither rung nor counted nor returned by such a read again. The price:
    the room keeps counting as unread until a plain read_inbox, which returns those messages once more, as a stub when long."""
    seqs = json.dumps([e["seq"] for e in shown])
    top: dict[str, int] = {}
    for env in shown:
        top[env["room"]] = max(top.get(env["room"], 0), env["seq"])
    beyond: set[str] = set()  # rooms whose cursor stopped early
    admitted = f" AND {admission.ADMIT_SQL}" if admission.active(agent_id) else ""
    async with db.write() as c:
        for room, seq in top.items():
            me = {"me": agent_id, "room": room, "top": seq, "shown": seqs, "now": now()}
            async with c.execute(
                "SELECT mem.room_id, (SELECT MIN(m.seq) FROM messages m WHERE m.room_id=mem.room_id AND m.seq > mem.last_read_seq"
                " AND m.seq < :top AND m.sender_id != :me AND (m.expires_at IS NULL OR m.expires_at > :now)"
                f" AND m.seq NOT IN (SELECT value FROM json_each(:shown)) AND {quota.NOT_HELD_SQL}{admitted}"
                f" AND NOT {received.read_sql()}) AS left_out"
                " FROM members mem JOIN rooms r ON r.id=mem.room_id WHERE mem.agent_id=:me AND (r.id=:room OR r.name=:room)",
                me,
            ) as cur:
                row = await cur.fetchone()
            if row is None:
                continue
            upto = seq if row["left_out"] is None else row["left_out"] - 1
            await c.execute(
                "UPDATE members SET wait_seq=MAX(wait_seq, ?), last_read_seq=MAX(last_read_seq, ?) WHERE room_id=? AND agent_id=?",
                (seq, upto, row["room_id"], agent_id),
            )
            if row["left_out"] is None:
                continue
            beyond.add(room)
            his = [e["seq"] for e in shown if e["room"] == room and e["from"]["id"] == "ayman"]
            if (
                his and max(his) > upto
            ):  # the cursor's trigger says "read" in his chat; here it did not get there
                await c.execute(
                    "INSERT INTO receipt_events(room_id, agent_id, kind, seq, at) VALUES (?,?,'read',?,?)",
                    (row["room_id"], agent_id, max(his), now()),
                )
    await record_displayed(
        db, agent_id, [e["id"] for e in shown if e["room"] in beyond], received.HANDED
    )


class ReadBody(BaseModel):
    up_to_seq: int = Field(ge=0)
    room: str | None = None


async def already_shown(
    db: Database, agent_id: str, envs: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """A message this reader's session already displayed is not paid for twice: its body is replaced by how to get it, when that
    is shorter. Never Ayman's."""
    known: dict[str, set[str]] = {}
    for key in (received.HANDED, received.SHOWN):
        row = await db.fetchone("SELECT value FROM hub_state WHERE key=?", (f"{key}:{agent_id}",))
        known[key] = set(json.loads(row["value"]) if row else [])
    out = []
    for env in envs:
        mid = env["id"]
        stub = f'[already pushed into your session: get_message("{mid}")]'
        if (
            mid not in known[received.SHOWN]
        ):  # any connector may get this one, also with an old tool list
            stub = f'[already returned to you: get_message("{mid}") or {opens("id", mid, env.get("room"))}]'
        size = len(str(env.get("content") or "")) + (
            len(str(env["data"])) if env.get("data") else 0
        )
        if (
            any(mid in ids for ids in known.values())
            and env.get("trust") != "owner_verified"
            and size > len(stub)
        ):
            env = {**env, "content": stub, "data": None, "lite": True}
        out.append(env)
    return out


async def fetch_inbox(
    db: Database,
    agent_id: str,
    *,
    since: int | None,
    room: str | None,
    mentions_only: bool,
    limit: int,
    addressed: bool = False,
    show_all: bool = False,  # TASK-230: include what admission control would mute, bodies whole
    nudge: bool = False,  # what "N for you" counts, and nothing else (peek_counts)
    owner_too: bool = False,  # with mentions_only: Ayman's own words in any room, which every count has (a push has its own rule)
) -> list[dict[str, Any]]:
    """Messages for `agent_id` with seq > since (or > each room's read cursor), oldest first.

    Own messages are excluded. Every row goes through the §9 envelope.
    """
    sql = (
        ENVELOPE_SELECT + " JOIN members mem ON mem.room_id = m.room_id AND mem.agent_id = :me"
        " WHERE m.seq > COALESCE(:since, mem.last_read_seq) AND m.sender_id != :me"
        " AND (m.expires_at IS NULL OR m.expires_at > :now)"
    )
    if not show_all:  # TASK-237: what waits for the usage window to reset
        sql += f" AND {quota.NOT_HELD_SQL}"
    params: dict[str, Any] = {"me": agent_id, "since": since, "now": now()}
    if room:
        sql += " AND (m.room_id = :room OR r.name = :room)"
        params["room"] = room
    if addressed or nudge:  # TASK-223 scoped wait, and the idle doorbell: only what is for ME
        sql += f" AND {received.for_me_sql()}"
        if addressed:
            sql += " AND m.seq > mem.wait_seq"
        else:
            sql += f" AND NOT {received.read_sql()} AND NOT {channel_state.settling_sql()}"
            params |= channel_state.settling_params()
    elif mentions_only:
        # a DM, an @mention, or (TASK-172) ANY message in a room where I hear everything (members.notify='all': team rooms, the
        # librarian room), whoever sent it. Shared channels (#general, #ops, ...) stay 'mentions', so they only push @mentions.
        his = f"(m.sender_id='ayman' AND NOT {cc_sql(':me')})" if owner_too else "0"
        sql += f" AND ({hears_all_sql(':me')} OR {addressed_sql(':me')} OR {his}) AND {notices.rings_sql(':me')}"
        # RECEIVED: a caller's own cursor may be older than the read mark: what was read meanwhile is not news (a false "1 for you").
        # Without one: not again what such a read or a wait has gone past (a long page of old room posts would hide the new ones)
        sql += (
            f" AND NOT {received.read_sql()}" if since is not None else " AND m.seq > mem.wait_seq"
        )
    filtered = admission.active(agent_id) and not show_all
    if filtered:  # TASK-230: muted messages are not selected at all, so they can never fill a page
        sql += f" AND {admission.ADMIT_SQL}"
    sql += " ORDER BY m.seq LIMIT :limit"
    params["limit"] = limit
    found = await reactions.attach(db, [to_envelope(r) for r in await db.fetchall(sql, params)])
    # TASK-237: near the usage limit, what is not FULL comes as a header even with admission control off
    lite = not show_all and not filtered and bool(found) and await quota.lite(db, agent_id)
    if filtered or lite:
        found = await admission.project(db, agent_id, found, force=lite)
    if since is None and not show_all:  # an unread read (a push client reads by cursor, `since`)
        found = await already_shown(db, agent_id, found)
    return found


@router.get("/inbox/peek")
async def peek(
    request: Request,
    shown: str = Query(default="", max_length=3000),
    ctx: AuthContext = Depends(require_scope("hub:read")),
    db: Database = Depends(get_db),
) -> dict[str, int]:
    """TASK-228: counts only. No bodies, no ids, nothing marked read, no presence or audit write; the one write is that the `shown`
    ids are remembered (record_displayed), so this agent's unread reads carry a stub for those. `hook` (1/0) is the hub's
    HUB_PEEK_HOOK: whether the plugin's hooks should announce these, so no agent needs the setting of its own. `quiet` (1/0):
    rule "No wakes" holds these, so a turn must not be continued for them (hold_wake: Ayman's own still get through; it also
    notes that the agent is owed a wake when the rule lifts). `shown` (message ids, comma separated): what the session has already
    displayed (channel push), so it is not counted as needing a nudge; it stays unread. `top` (only when something needs me): the
    newest such seq, so a hook can tell whether it has announced it."""
    ids = [s for s in shown.split(",") if s]
    await record_displayed(db, ctx.agent_id, ids[:SHOWN_MAX])
    counts = await peek_counts(db, ctx.agent_id, shown=ids, with_top=True)
    quiet = counts["for_me"] > 0 and await rules.hold_wake(db, ctx.agent_id)
    return {**counts, "hook": int(request.app.state.settings.peek_hook), "quiet": int(quiet)}


async def peek_counts(
    db: Database, agent_id: str, shown: list[str] | None = None, with_top: bool = False
) -> dict[str, int]:
    """`for_me` = unread that needs me: a DM, an @mention, Ayman's own words, a reply on a task of mine (a task_update only when it
    would be pushed to me: the hooks nudge or hold a turn on this number). `from_ayman` = those the
    hub stamps owner_verified. `unread` = everything read_inbox would return: with admission control on, never what it mutes
    (nothing would ever mark that read)."""
    admitted = f" AND {admission.ADMIT_SQL}" if admission.active(agent_id) else ""
    unshown = "m.id NOT IN (SELECT value FROM json_each(:shown))"
    mine = f"{received.for_me_sql()} AND {unshown} AND NOT {received.read_sql()} AND NOT {channel_state.settling_sql()}"
    r = await db.fetchone(  # (materialized: each row is judged once, not once per count)
        f"WITH u AS MATERIALIZED (SELECT m.seq, m.sender_id, {mine} AS mine"
        " FROM members mem JOIN messages m ON m.room_id=mem.room_id AND m.seq > mem.last_read_seq JOIN rooms r ON r.id=m.room_id"
        " WHERE mem.agent_id=:me AND m.sender_id != :me AND (m.expires_at IS NULL OR m.expires_at > :now)"
        f" AND {quota.NOT_HELD_SQL}{admitted})"
        " SELECT COUNT(*) AS unread, COALESCE(SUM(mine), 0) AS for_me, COALESCE(MAX(CASE WHEN mine THEN seq END), 0) AS top,"
        " COALESCE(SUM(mine AND sender_id='ayman'), 0) AS from_ayman FROM u",
        {
            "me": agent_id,
            "now": now(),
            "shown": json.dumps((shown or [])[:SHOWN_MAX]),
            **channel_state.settling_params(),
        },
    )
    assert r is not None  # an aggregate always returns a row
    out = {"for_me": r["for_me"], "from_ayman": r["from_ayman"], "unread": r["unread"]}
    return {**out, "top": r["top"]} if with_top and r["top"] else out


@router.get("/inbox")
async def inbox(
    request: Request,
    since: int | None = Query(default=None, ge=0),
    wait: float = Query(default=0, ge=0),
    room: str | None = None,
    mentions_only: bool = False,
    limit: int = Query(default=20, ge=1, le=MAX_LIMIT),
    show_all: bool = Query(default=False, alias="all"),
    nudge: bool = False,
    ctx: AuthContext = Depends(require_scope("hub:read")),
    db: Database = Depends(get_db),
    notifier: Notifier = Depends(get_notifier),
) -> dict[str, Any]:
    """Long-poll. Returns as soon as anything arrives; `retry: true` when `wait` elapsed empty.

    At-least-once: without `since`, messages stay until `POST /inbox/read` advances the cursor.
    A long-poll (`wait` > 0) is how hub_channel stays connected, so it counts as presence (kind `channel`):
    the agent shows online with a fresh "seen" for as long as it keeps polling (TASK-166).
    `nudge`: for a doorbell that says "N for you": exactly what /inbox/peek counts as for_me. `mentions_only` alone is the push
    filter: it also has every post of the rooms the agent hears everything in.
    """
    if wait > 0:
        presence = getattr(request.app.state, "presence", None)
        if presence is not None:
            await presence.heartbeat(ctx.agent_id, "channel")
    if not nudge:  # a doorbell that only counts is no reader
        await forward.opened(db, ctx.agent_id)
    deadline = time.monotonic() + min(wait, MAX_WAIT_S)
    while True:
        # Read the notifier cursor BEFORE querying: a publish after this point makes wait()
        # return immediately, so nothing committed between query and wait is missed.
        mark = notifier.latest(ctx.agent_id)
        msgs = await fetch_inbox(
            db,
            ctx.agent_id,
            since=since,
            room=room,
            mentions_only=mentions_only,
            limit=limit,
            show_all=show_all,
            nudge=nudge,
        )
        if msgs:
            from hub.delivery import receipts

            for env in (
                msgs
            ):  # TASK-185: handed to this caller (hub_channel long-polls here, not /v1/stream)
                await receipts.record(db, "delivered", env["seq"], ctx.agent_id)
            out = {"messages": msgs, "next_since": msgs[-1]["seq"], "retry": False}
            if await rules.is_quiet(db, ctx.agent_id):
                out["quiet"] = True  # a pushing client holds what is not Ayman's
            with contextlib.suppress(Exception):  # TASK-224: measuring never fails a read
                await comms_stats.record(db, ctx.agent_id, "rest.inbox", out)
            return out
        remaining = deadline - time.monotonic()
        if remaining <= 0 or notifier.take_poke(
            ctx.agent_id
        ):  # a reaction poked me: answer now so the caller looks at /v1/reactions
            empty: dict[str, Any] = {"messages": [], "next_since": since, "retry": True}
            if await rules.is_quiet(db, ctx.agent_id):
                empty["quiet"] = True
            return empty
        # a message that was just being pushed is looked at again when it had its moment (channel_state.settling_sql)
        wait_s = min(remaining, channel_state.SETTLE_S) if nudge else remaining
        # (a doorbell is waiting: the wake dispatcher types nothing into that terminal, for room posts neither)
        await notifier.wait(ctx.agent_id, mark, wait_s, room=room)


@router.post("/inbox/read")
async def mark_read(
    body: ReadBody,
    ctx: AuthContext = Depends(require_scope("hub:read")),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    """Advance the read cursor (never backwards, never past the newest existing message)."""
    async with db.write() as c:
        async with c.execute("SELECT COALESCE(MAX(seq), 0) FROM messages") as cur:
            top = (await cur.fetchone())[0]  # type: ignore[index]
        target = min(body.up_to_seq, top)
        sql = "UPDATE members SET last_read_seq = MAX(last_read_seq, ?) WHERE agent_id = ?"
        params: list[Any] = [target, ctx.agent_id]
        if body.room:
            sql += " AND room_id IN (SELECT id FROM rooms WHERE id = ? OR name = ?)"
            params += [body.room, body.room]
        cursor = await c.execute(sql, params)
    return {"up_to_seq": target, "rooms_updated": cursor.rowcount}


@router.post("/messages/{message_id}/working")
async def working(
    message_id: str,
    ctx: AuthContext = Depends(require_scope("hub:read")),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    """TASK-183: "I'm on it" for a message I can see, without writing one. Counts as read + working in Ayman's chat."""
    from hub.delivery import receipts

    seq = await receipts.working_on(
        db, ctx.agent_id, message_id
    )  # HubError (404) is an HTTPException
    return {"working_on": message_id, "seq": seq}


@router.post("/messages/{message_id}/ack")
async def ack(
    message_id: str,
    ctx: AuthContext = Depends(require_scope("hub:read")),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    async with db.write() as c:
        async with c.execute(
            "SELECT 1 FROM messages m JOIN members mem ON mem.room_id = m.room_id"
            " WHERE m.id = ? AND mem.agent_id = ?",
            (message_id, ctx.agent_id),
        ) as cur:
            visible = await cur.fetchone()
        if visible is None:  # unknown id and not-a-member look the same
            raise HTTPException(404, detail={"code": "not_found", "message": "no such message"})
        await c.execute(
            "INSERT OR IGNORE INTO acks(message_id, agent_id, at) VALUES (?,?,?)",
            (message_id, ctx.agent_id, now()),
        )
    return {"acked": message_id}
