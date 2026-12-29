"""Send and read messages. Sender identity always comes from the AuthContext (the token)."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from hub.agents import alias
from hub.auth.deps import AuthContext
from hub.auth.tokens import in_seconds
from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import new_id, now
from hub.delivery import quota
from hub.limits import Limits
from hub.limits import manager as limits_cfg
from hub.limits.manager import HOP_LIMIT
from hub.messages import attachments as atts
from hub.messages import attention, forward, reactions, reserved, system_posts, text_mentions
from hub.messages.envelope import ENVELOPE_SELECT, OWNER_ID, to_envelope
from hub.rooms import perms
from hub.rooms import service as rooms
from hub.rooms.errors import HubError

MAX_BODY_BYTES = 16 * 1024
MAX_DATA_BYTES = 64 * 1024
MAX_MENTIONS = 20
EVERYONE = ("everyone", "@everyone")
EVERYONE_PER_HOUR = 3
NOW_PER_HOUR = (
    4  # ROOM-RING-BUNDLE: sends with `now` per sender; past it the message is bundled as usual
)
_MENTION = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
API_KINDS = ("text", "status", "handoff")  # task kinds arrive via the task tools, system via hub
log = logging.getLogger("hub.messages")


CLIENT_ID_MAX = 64
CLIENT_ID_KEEP_S = 24 * 3600
NON_AGENT_KINDS = ("human", "system")  # a message from one of these resets the chain


def _is_agent(kind: str, tier: str | None = None) -> bool:
    return kind not in NON_AGENT_KINDS and tier != "owner"


async def _chain_prev(conn: Any, room_id: str, root: str | None) -> Any:
    """Previous message in the chain: the thread if thread_root is set, else the room. A task's state changes (`task_update`,
    written by the hub with hop 0) are not part of it: counting them let an assignee flip working / input_required between two
    messages and start from zero every time."""
    if root is not None:
        sql = (
            "SELECT m.seq, m.id, m.sender_id, m.hop, m.chain_id, m.created_at, a.kind, a.trust_tier FROM messages m "
            "JOIN agents a ON a.id=m.sender_id WHERE (m.id=? OR m.thread_root=?) AND m.kind != 'task_update' "
            "ORDER BY m.seq DESC LIMIT 1"
        )
        params: tuple = (root, root)
    else:
        sql = (
            "SELECT m.seq, m.id, m.sender_id, m.hop, m.chain_id, m.created_at, a.kind, a.trust_tier FROM messages m "
            "JOIN agents a ON a.id=m.sender_id WHERE m.room_id=? AND m.kind != 'task_update' ORDER BY m.seq DESC LIMIT 1"
        )
        params = (room_id,)
    async with conn.execute(sql, params) as cur:
        return await cur.fetchone()


def _depth(last: Any, sender_id: str) -> int:
    """The hop of an agent's message that follows `last`: 0 after nothing or after a human/system message; one deeper after another
    agent; the same agent again goes no deeper, but at the limit it must not slip past the breaker by monologuing."""
    if last is None or not _is_agent(last["kind"], last["trust_tier"]):
        return 0
    if last["sender_id"] != sender_id:
        return last["hop"] + 1
    return last["hop"] if last["hop"] < HOP_LIMIT - 1 else HOP_LIMIT


def _idle(last: Any, now_ts: str) -> bool:
    try:
        then = datetime.fromisoformat(str(last["created_at"]).replace("Z", "+00:00"))
        return (
            datetime.fromisoformat(now_ts.replace("Z", "+00:00")) - then
        ).total_seconds() > limits_cfg.CHAIN_IDLE_RESET_S
    except ValueError:
        return False


async def _person_spoke_at(conn: Any, room_id: str) -> int:
    """seq of the newest message from a person (not the system) in the room; 0 when there is none."""
    async with conn.execute(
        "SELECT COALESCE(MAX(m.seq), 0) AS s FROM messages m JOIN agents a ON a.id=m.sender_id "
        "WHERE m.room_id=? AND a.kind != 'system' AND (a.kind='human' OR a.trust_tier='owner')",
        (room_id,),
    ) as cur:
        row = await cur.fetchone()
    return row["s"] if row else 0


# Comms v2 §6: work anchored to the hub is not chatter. `x` is a message row. A task assignment, a directive or an ask STARTS a
# chain of its own; a report CLOSES its chain; the hub's decisions and events never count. `data.kind` of these is refused from
# anyone but the hub (reserved.check_data), so a sender cannot claim it.
_ANCHOR_SQL = (
    "(m.kind='task' OR EXISTS (SELECT 1 FROM tasks t WHERE t.message_id=m.id)"
    " OR lower(COALESCE(json_extract(m.data,'$.kind'),'')) LIKE 'directive%'"
    " OR lower(COALESCE(json_extract(m.data,'$.kind'),'')) IN ('ask','report','decision','event'))"
)
# a chain is over once its task is up for review or finished, or a report is in it
_CLOSED_SQL = (
    "(EXISTS (SELECT 1 FROM tasks t WHERE (t.message_id=COALESCE(m.chain_id, m.id) OR t.message_id=m.thread_root)"
    " AND t.state IN ('review','completed'))"
    " OR EXISTS (SELECT 1 FROM messages x WHERE x.room_id=m.room_id AND x.chain_id=COALESCE(m.chain_id, m.id)"
    " AND lower(COALESCE(json_extract(x.data,'$.kind'),''))='report'))"
)


def _is_anchor(kind: str, task: bool, data: dict[str, Any] | None) -> bool:
    word = str((data or {}).get("kind") or "").strip().lower()
    return (
        task
        or kind == "task"
        or word.startswith("directive")
        or word in ("ask", "report", "decision", "event")
    )


async def _reopened_since(conn: Any, last: Any) -> int:
    """How many times the task `last` belongs to was taken back out of review / done after `last` was said. Each counts as one
    hop: reopening is not a way to start again."""
    async with conn.execute(
        "SELECT COUNT(*) AS n FROM messages u JOIN messages x ON x.seq=? AND u.room_id=x.room_id"
        " AND u.thread_root IN (x.id, x.thread_root, x.chain_id)"
        " WHERE u.kind='task_update' AND u.seq > x.seq AND json_extract(u.data,'$.state') NOT IN ('review','completed')"
        " AND (SELECT json_extract(p.data,'$.state') FROM messages p WHERE p.thread_root=u.thread_root AND p.kind='task_update'"
        " AND p.seq < u.seq ORDER BY p.seq DESC LIMIT 1) IN ('review','completed')",
        (last["seq"],),
    ) as cur:
        row = await cur.fetchone()
    return row["n"] if row else 0


async def _mention_prev(conn: Any, room_id: str, sender_id: str, now_ts: str) -> list[Any]:
    """W2-1: what an agent's post that @mentions someone in a group room continues. Every chain in which somebody's CHATTER
    @mentioned the sender since a person last spoke there (that is what handed them the turn): the chain's newest message, if it
    is still inside the idle window. Handing out a task (or a directive, ask, report) is work, not chatter: being mentioned by
    one continues nothing, so a lead dispatching and hearing back is not a loop; and a chain whose task is done or in review is
    over. Everything else said, in a task's thread too, counts: two agents at each other, and a ring of any size, are one
    chain, and posting twice cannot slip past the limit."""
    spoke = await _person_spoke_at(conn, room_id)
    async with conn.execute(
        "SELECT COALESCE(m.chain_id, m.id) AS chain, MAX(m.seq) AS s FROM messages m WHERE m.room_id=? AND m.seq > ?"
        " AND m.mentions IS NOT NULL AND EXISTS (SELECT 1 FROM json_each(m.mentions) WHERE value=?)"
        f" AND NOT {_ANCHOR_SQL} AND NOT {_CLOSED_SQL}"
        " GROUP BY chain ORDER BY s DESC LIMIT 20",
        (room_id, spoke, sender_id),
    ) as cur:
        chains = await cur.fetchall()
    found = []
    for r in chains:
        async with conn.execute(
            "SELECT m.seq, m.id, m.sender_id, m.hop, m.chain_id, m.created_at, a.kind, a.trust_tier FROM messages m "
            "JOIN agents a ON a.id=m.sender_id WHERE m.room_id=? AND m.seq > ? AND (m.chain_id=? OR m.id=?)"
            " ORDER BY m.seq DESC LIMIT 1",
            (room_id, spoke, r["chain"], r["chain"]),
        ) as cur:
            last = await cur.fetchone()
        if last is not None and not _idle(last, now_ts):
            found.append(last)
    return found


async def _lineage(
    conn: Any, room_id: str, sender_id: str, targets: list[str], now_ts: str
) -> tuple[int, str, str] | None:
    """W2-1b: (hop, chain, parent) of a NEW task in a group room, or None when it starts a line of work of its own.

    Its parent is the task its creator was handed last (mentioned, or took on) that is open or inside the idle window, since a
    person last spoke; the link is kept in `caused_by` and closing a task never erases it. The hop is the number of BACK-EDGES
    on that line: a task handed to an agent who already appears in it, as an ancestor's creator or assignee. Fanning work out
    and handing it on add none, however many tasks; going round (two agents, or any ring) adds one per turn. A task handed to
    nobody in particular, under one that was handed to nobody in particular, counts too (a ring through claims)."""
    spoke = await _person_spoke_at(conn, room_id)
    cutoff = (
        datetime.fromisoformat(now_ts.replace("Z", "+00:00"))
        - timedelta(seconds=limits_cfg.CHAIN_IDLE_RESET_S)
    ).isoformat(timespec="milliseconds").replace("+00:00", "Z")  # fmt: skip
    async with conn.execute(
        "SELECT m.id, m.hop, m.chain_id, m.mentions FROM messages m JOIN tasks t ON t.message_id=m.id WHERE m.room_id=?"
        " AND m.kind='task' AND m.seq > ? AND m.sender_id != ?"
        " AND (t.assignee_id=? OR EXISTS (SELECT 1 FROM json_each(m.mentions) WHERE value=?))"
        " AND (t.state NOT IN ('review','completed','failed','canceled') OR m.created_at >= ?)"
        " ORDER BY m.seq DESC LIMIT 1",
        (room_id, spoke, sender_id, sender_id, sender_id, cutoff),
    ) as cur:
        parent = await cur.fetchone()
    if parent is None:
        return None
    async with conn.execute(
        "WITH RECURSIVE up(id) AS (SELECT ? UNION SELECT m.caused_by FROM messages m JOIN up ON m.id=up.id"
        " WHERE m.caused_by IS NOT NULL)"
        " SELECT m.sender_id, m.mentions, t.assignee_id FROM up JOIN messages m ON m.id=up.id"
        " JOIN tasks t ON t.message_id=m.id",
        (parent["id"],),
    ) as cur:
        line = await cur.fetchall()
    there = set()
    for r in line:
        there.update([r["sender_id"], r["assignee_id"], *json.loads(r["mentions"] or "[]")])
    back = bool(there & set(targets)) if targets else not json.loads(parent["mentions"] or "[]")
    return parent["hop"] + back, parent["chain_id"] or parent["id"], parent["id"]


async def _compute_hop(
    conn: Any,
    room: Any,
    root: str | None,
    sender_id: str,
    sender_kind: str,
    tier: str,
    now_ts: str,
    mentions: list[str] | None = None,
    anchor: bool = False,  # this message is itself a task assignment, directive, ask or report
    task: bool = False,  # ... a new task
) -> tuple[int, str | None, str | None]:
    """(hop, chain id of the message this one continues, the id of an @mention it answers or None). Reply depth in agent-only chains (lead decision): a thread is a chain; a DM
    room is one too, threaded or not (TASK-223: answering under an OLDER message used to start the count again, so two agents could
    loop for ever); a group post that is not a reply has hop 0, except with HUB_COMMS_V2_PAIR_LIMIT set (W2-1): then an
    @mentioning post continues the chain that @mentioned its sender. A human/owner sender or predecessor resets. With HUB_COMMS_V2_CHAINS
    a new top-level DM message after a long silence starts a new chain."""
    if not _is_agent(sender_kind, tier):
        return 0, None, None
    if anchor and room["kind"] != "dm" and limits_cfg.PAIR_LIMIT:
        if task:  # W2-1b: unless it was handed on from other work (see _lineage)
            if found := await _lineage(conn, room["id"], sender_id, mentions or [], now_ts):
                return found
        return 0, None, None  # new work: a chain of its own
    before = []
    answered: list[Any] = []
    if root is not None:
        before.append(await _chain_prev(conn, room["id"], root))
    if room["kind"] == "dm":
        last = await _chain_prev(conn, room["id"], None)
        if root is None and limits_cfg.CHAINS and last is not None and _idle(last, now_ts):
            return 0, None, None
        before.append(last)
        spoke = await _person_spoke_at(
            conn, room["id"]
        )  # a person anywhere in the DM reopens every thread of it
        before = [m for m in before if m is not None and m["seq"] >= spoke]
    elif (
        mentions and limits_cfg.PAIR_LIMIT
    ):  # W2-1, a group room, threaded or not; with the loop caps on
        answered = await _mention_prev(conn, room["id"], sender_id, now_ts)
        before += answered
    best: tuple[int, str | None] = (0, None)
    cause: str | None = None
    for last in before:
        if last is None or not _is_agent(last["kind"], last["trust_tier"]):
            continue  # nothing, or a person / the hub spoke: hop 0 and no chain to carry on
        hop = _depth(last, sender_id) + await _reopened_since(conn, last)
        if hop > best[0] or (best[1] is None and hop == best[0]):
            best = (hop, last["chain_id"] or last["id"])
            cause = last["id"] if any(last is a for a in answered) else None
    return best[0], best[1], cause


async def _pair_paused(conn: Any, room_id: str, chain: str, sender_id: str) -> bool:
    """TASK-223: two agents and nobody else, PAIR_LIMIT messages into one chain: it stops until a person speaks."""
    if not limits_cfg.PAIR_LIMIT:
        return False
    async with conn.execute(
        "SELECT COUNT(*) AS n, COUNT(DISTINCT sender_id) AS who FROM (SELECT sender_id FROM messages WHERE room_id=? AND"
        " (chain_id=? OR id=?) AND NOT (kind='task' AND caused_by IS NOT NULL) UNION ALL SELECT ?)",
        (room_id, chain, chain, sender_id),
    ) as cur:
        r = await cur.fetchone()
    return r["who"] == 2 and r["n"] > limits_cfg.PAIR_LIMIT


async def send_message(
    db: Database,
    ctx: AuthContext,
    room_ref: str,
    body: str,
    *,
    data: dict[str, Any] | None = None,
    kind: str = "text",
    thread_root: str | None = None,
    mentions: list[str]
    | None = None,  # agent ids/aliases; "everyone" or "@everyone" = the whole room (guarded)
    cc: list[str]
    | None = None,  # ROOM-ADDRESSING: members who get it for their information and are never rung
    requires_ack: bool = False,
    ring_now: bool = False,  # ROOM-RING-BUNDLE (`now` to callers): rings at once instead of joining a bundle
    attachments: list[str] | None = None,  # ids of pending uploads (TASK-165)
    task: bool = False,  # also create the tasks row (state=submitted) in the same transaction
    limits: Limits,  # required: no silent unlimited path
    client_msg_id: str
    | None = None,  # TASK-228: the caller's own id for this send; a repeat returns the first result
    from_hub: bool = False,  # hub code writing its own typed message; no request can set it
    owner_attention: tuple[str, str]
    | None = None,  # TASK-244: (class, subject) of a message to Ayman, set by hub code only
    check: Callable[[Any], Awaitable[None]]
    | None = None,  # the caller's own rule, run inside the write that stores the message; raises to refuse
) -> dict[str, Any]:
    if "hub:send" not in ctx.scopes:
        await rooms.deny(db, ctx, "message.send", room_ref, (403, "missing scope hub:send"))
    if client_msg_id is not None and not 0 < len(client_msg_id) <= CLIENT_ID_MAX:
        raise HubError(422, f"client_msg_id must be 1-{CLIENT_ID_MAX} characters")
    # CARD-TRUTH B6: a task with no title is nobody's; refused here, whoever makes it
    if task or kind == "task":
        said = (
            ((data or {}).get("task") or {}).get("title")
            if isinstance((data or {}).get("task"), dict)
            else None
        )
        if not isinstance(said, str) or not said.strip():
            raise HubError(
                422,
                "a task needs a title (data.task.title): max 60 characters, the rest goes in the spec",
            )
    # before every limit: a retry of something already stored costs nothing and cannot be refused for having been sent
    if client_msg_id and (first := await _sent_committed(db, ctx.agent_id, client_msg_id)):
        return first
    if not (from_hub or ctx.agent_id == "system"):
        reserved.check_data(data)  # nobody else may pass for the hub's directives and notices
    room = await rooms.get_room(db, room_ref, ctx)
    me = await rooms.get_member(db, room["id"], ctx.agent_id)
    d = perms.can_post(room["kind"], room["post_policy"], me["role"] if me else None, ctx.tier)
    if d is None and room["archived_at"]:
        d = (409, "room is archived")
    if d:
        await rooms.deny(db, ctx, "message.send", room["id"], d)
    await limits.guard_paused(db, ctx)
    att_ids = atts.check_ids(attachments)
    if not body.strip() and not att_ids:
        raise HubError(422, "body must not be empty")
    if len(body.encode()) > MAX_BODY_BYTES:
        raise HubError(413, "body exceeds 16 KB")
    data_json = json.dumps(data, separators=(",", ":")) if data is not None else None
    if data_json is not None and len(data_json.encode()) > MAX_DATA_BYTES:
        raise HubError(413, "data exceeds 64 KB")
    everyone = any(m in EVERYONE for m in mentions or [])
    mentions = await _agent_list(db, [m for m in mentions or [] if m not in EVERYONE], "mentions")
    cc = await _agent_list(db, cc or [], "cc")
    if (everyone or cc) and room["kind"] == "dm":
        raise HubError(422, "@everyone and cc are for rooms: a DM already reaches its one reader")
    if cc:
        here = {
            r["agent_id"]
            for r in await db.fetchall(
                "SELECT agent_id FROM members WHERE room_id=?", (room["id"],)
            )
        }
        if outside := [a for a in cc if a not in here]:
            raise HubError(422, f"cc: not in this room: {', '.join(outside)}")
    if everyone:
        await _may_ring_everyone(db, ctx, room)
    agent = await db.fetchone("SELECT kind FROM agents WHERE id=?", (ctx.agent_id,))
    sender_kind = agent["kind"] if agent else ctx.kind

    await limits.check_send(db, ctx, room["id"])
    msg_id, ts = new_id(), now()
    expires = (
        (datetime.now(UTC) + timedelta(days=room["retention_days"]))
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )
    try:
        return await _insert(
            db, ctx, room, msg_id, ts, expires, sender_kind, body, data_json, kind,
            thread_root, mentions, requires_ack, task, att_ids, client_msg_id, owner_attention, cc, everyone,
            ring_now,
            from_hub or ctx.agent_id == "system",
            check=check,
        )  # fmt: skip
    except _PairLimit as e:
        await _pair_alert(db, ctx, room, e.chain, e.tasks)
        said = (
            f"tasks were handed back more than {limits_cfg.PAIR_LIMIT} times in one line of work"
            if e.tasks
            else f"two agents exchanged {limits_cfg.PAIR_LIMIT} messages in this chain"
        )
        raise HubError(
            409,
            {"code": "pair_limit", "message": f"{said}; it is paused until a person posts here"},
        ) from None
    except _HopLimit as e:
        await _hop_alert(db, ctx, room, e.root, e.mention, e.chain)
        raise HubError(
            409,
            {
                "code": "hop_limit",
                "message": f"chain reached hop {HOP_LIMIT}; further agent messages are blocked",
            },
        ) from None


async def _agent_list(db: Database, names: list[str], field: str) -> list[str]:
    names = list(dict.fromkeys(names))
    if len(names) > MAX_MENTIONS or not all(_MENTION.match(m) for m in names):
        raise HubError(422, f"{field}: at most 20 agent ids (a-z0-9._-, up to 64 chars)")
    return await alias.resolve_many(db, names)  # an alias names the agent (TASK-121)


async def _may_ring_everyone(db: Database, ctx: AuthContext, room: Any) -> None:
    """ROOM-ADDRESSING: @everyone is Ayman's, the room's team lead's, or (a room of no team) its creator's."""
    if ctx.agent_id == OWNER_ID:
        return
    team = await db.fetchone("SELECT lead_agent_id FROM teams WHERE room_id=?", (room["id"],))
    allowed = team["lead_agent_id"] if team else room["created_by"]
    if ctx.agent_id != allowed:
        await rooms.deny(
            db, ctx, "message.everyone", room["id"],
            (403, "@everyone is for the room's lead: @mention who must act, cc who should know"),
        )  # fmt: skip


AGAIN = "\nStopped again today: "


class _PairLimit(Exception):
    def __init__(self, chain: str, tasks: bool = False) -> None:
        self.chain, self.tasks = chain, tasks


async def _tell_breaker(
    c: Any,
    ctx: AuthContext,
    room: Any,
    key: str,
    chain: str | None,
    text: str,
    data: dict[str, Any],
) -> None:
    """One line to Ayman per group of agents and day (his day). A further exchange of theirs that is stopped the same day is counted
    on that line; one stopped exchange (`key`) is told or counted once, however often its agents try again. The same exchange stopped
    again after a person reopened it (`<exchange>@<that person's message>`) is news: a line of its own."""
    async with c.execute(
        "SELECT 1 FROM messages WHERE room_id=? AND kind='system' AND (json_extract(data,'$.chain_key')=?"
        " OR EXISTS (SELECT 1 FROM json_each(data,'$.more') WHERE value=?))",
        (system_posts.OWNER_ROOM, key, key),
    ) as cur:
        if await cur.fetchone() is not None:
            return
    async with c.execute(
        "SELECT DISTINCT m.sender_id FROM messages m JOIN agents a ON a.id=m.sender_id WHERE m.room_id=? AND (m.chain_id=? OR m.id=?)"
        " AND a.kind NOT IN ('human','system')",
        (room["id"], chain, chain),
    ) as cur:
        agents = sorted({ctx.agent_id, *(r["sender_id"] for r in await cur.fetchall())})
    who, where = ",".join(agents), room["name"] or room["id"]
    async with c.execute(
        "SELECT seq, body, data FROM messages WHERE room_id=? AND kind='system' AND created_at >= ?"
        " AND json_extract(data,'$.agents')=? ORDER BY seq DESC LIMIT 1",
        (system_posts.OWNER_ROOM, attention.day_start(datetime.now(UTC)), who),
    ) as cur:
        line = await cur.fetchone()
    kept = json.loads(line["data"]) if line else {}
    keys = [k for k in (kept.get("chain_key"), *kept.get("more", [])) if k]
    same = key.partition("@")[0]
    if line is None or ("@" in key and any(k.partition("@")[0] == same for k in keys)):
        named = ", ".join(agents[:4]) + (f" and {len(agents) - 4} more" if len(agents) > 4 else "")
        data = {**data, "chain_key": key, "room_id": room["id"], "agents": who}
        await system_posts.dispatch_owner(c, f"{text} Agents: {named}.", data, cls=attention.REPORT)
        return
    more = [*kept.get("more", []), key]
    rooms_ = sorted({*kept.get("rooms", []), where})
    places = ", ".join(rooms_[:4]) + (" and others" if len(rooms_) > 4 else "")
    times = "once" if len(more) == 1 else f"{len(more)} times"
    body = f"{line['body'].split(AGAIN)[0]}{AGAIN}{times} (in {places})."
    await c.execute(
        "UPDATE messages SET body=?, data=? WHERE seq=?",
        (body, json.dumps({**kept, "more": more, "rooms": rooms_}), line["seq"]),
    )


async def _pair_alert(
    db: Database, ctx: AuthContext, room: Any, chain: str, tasks: bool = False
) -> None:
    """Ayman is told of a paused chain (`_tell_breaker`); every refused send is audited."""
    async with db.write() as c:
        text = (
            "Loop breaker: tasks handed back and forth were stopped"
            if tasks
            else f"Loop breaker: two agents were stopped after {limits_cfg.PAIR_LIMIT} messages"
        ) + f" in {room['name'] or room['id']}."
        await _tell_breaker(c, ctx, room, f"pair:{chain}", chain, text, {"alert": "pair_limit"})
        await audit(c, ctx.agent_id, "limit.pair", room["id"], {"chain": chain}, ok=False)


class _HopLimit(Exception):
    def __init__(self, root: str | None, mention: bool = False, chain: str | None = None) -> None:
        self.root, self.mention, self.chain = root, mention, chain


async def _hop_alert(
    db: Database,
    ctx: AuthContext,
    room: Any,
    root: str | None,
    mention: bool = False,
    line: str | None = None,  # the chain its messages are in
) -> None:
    """Tell Ayman of a tripped chain (a human reply reopens it, so a later trip counts again; `_tell_breaker`), and audit every
    refused send."""
    chain = root or room["id"]
    where, params = (
        ("(m.id=? OR m.thread_root=?)", (root, root))
        if root
        and room["kind"]
        != "dm"  # in a DM a person's post anywhere reopens, so it also starts a new alert
        else ("m.room_id=?", (room["id"],))
    )
    async with db.write() as c:
        async with c.execute(
            "SELECT COALESCE(MAX(m.seq), 0) AS s FROM messages m JOIN agents a ON a.id=m.sender_id "
            f"WHERE {where} AND (a.kind IN ('human','system') OR a.trust_tier='owner')",
            params,
        ) as cur:
            row = await cur.fetchone()
        key = f"{chain}@{row['s'] if row else 0}"
        name = room["name"] or room["id"]
        text = (
            f"Loop breaker: agents @mentioning each other in {name} reached hop {HOP_LIMIT}; "
            "that exchange is blocked until a person posts there."
            if mention
            else f"Loop breaker: {f'thread {root} in {name}' if root else f'room {name}'} reached hop {HOP_LIMIT}; agent messages in it "
            "are blocked until a human replies."
        )
        data = {"alert": "hop_limit", "thread_root": root}
        await _tell_breaker(c, ctx, room, key, line, text, data)
        await audit(c, ctx.agent_id, "limit.hop", room["id"], {"chain": chain}, ok=False)


async def _insert(
    db: Database,
    ctx: AuthContext,
    room: Any,
    msg_id: str,
    ts: str,
    expires: str,
    sender_kind: str,
    body: str,
    data_json: str | None,
    kind: str,
    thread_root: str | None,
    mentions: list[str],
    requires_ack: bool,
    task: bool,
    att_ids: list[str],
    client_msg_id: str | None = None,
    owner_attention: tuple[str, str] | None = None,
    cc: list[str] | None = None,
    everyone: bool = False,
    ring_now: bool = False,
    hubs_words: bool = False,  # written by hub code: its text is not read for @names
    check: Callable[[Any], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    explicit = mentions  # SEND-ONLY-FORWARD copies go for names the sender typed, not for @everyone
    async with db.write() as c:
        # the first check ran outside the lock: two retries racing each other are settled here
        if client_msg_id and (first := await _sent_before(db, ctx.agent_id, client_msg_id)):
            return first
        # Re-check inside the transaction: a removal/archive may have landed since the first check.
        async with c.execute(
            "SELECT m.role, r.archived_at FROM rooms r LEFT JOIN members m "
            "ON m.room_id=r.id AND m.agent_id=? WHERE r.id=?",
            (ctx.agent_id, room["id"]),
        ) as cur:
            cur_state = await cur.fetchone()
        again = perms.can_post(
            room["kind"],
            room["post_policy"],
            cur_state["role"] if cur_state else None,
            ctx.tier,
        )
        if again is None and (cur_state is None or cur_state["archived_at"]):
            again = (409, "room is archived")
        if again:
            raise HubError(*again)
        if check:
            await check(c)
        if (
            everyone
        ):  # counted and expanded in the transaction, so two sends cannot both be the third
            if ctx.agent_id != OWNER_ID:
                async with c.execute(
                    "SELECT COUNT(*) FROM messages WHERE room_id=? AND sender_id=? AND everyone=1 AND created_at>?",
                    (room["id"], ctx.agent_id, in_seconds(-3600)),
                ) as cur:
                    used = await cur.fetchone()
                if used and used[0] >= EVERYONE_PER_HOUR:
                    raise HubError(
                        429,
                        f"@everyone: {EVERYONE_PER_HOUR} per room per hour; use cc for information, @name for who must act",
                    )
            async with c.execute(
                "SELECT mem.agent_id FROM members mem JOIN agents a ON a.id=mem.agent_id WHERE mem.room_id=?"
                " AND mem.agent_id != ? AND mem.notify != 'none' AND a.revoked_at IS NULL",
                (room["id"], ctx.agent_id),
            ) as cur:
                members = [r["agent_id"] for r in await cur.fetchall()]
            mentions = list(dict.fromkeys([*mentions, *members]))
        # TEXT-MENTION: "@name" in a room message is a mention like any other, so it goes in before every limit below reads them
        from_text: list[str] = []
        outside: list[str] = []
        over: list[str] = []
        unread: list[str] = []  # named by an external sender, whose text is not read
        if room["kind"] != "dm" and not hubs_words and "@" in body:
            if await text_mentions.from_outside(c, ctx.tier, data_json):
                named = await text_mentions.skipped(
                    c, room["id"], ctx.agent_id, ctx.tier, data_json, body
                )
                unread = [a for a in named if a not in mentions and a not in (cc or [])]
            else:
                here, outside = await text_mentions.resolve(c, room["id"], ctx.agent_id, body)
                new = [a for a in here if a not in mentions and a not in (cc or [])]  # cc stays cc
                free = max(0, MAX_MENTIONS - len(mentions))
                from_text, over = new[:free], new[free:]
                mentions = [*mentions, *from_text]
                explicit = [
                    *explicit,
                    *from_text,
                ]  # typed by the sender: a send-only address is copied
        cc = [a for a in cc or [] if a not in mentions]  # a mention wins
        # a DM rings at once anyway: it uses no allowance
        ring_now, capped = ring_now and room["kind"] != "dm", False
        if ring_now:  # counted in the transaction, so two sends cannot both be the fourth
            async with c.execute(
                "SELECT COUNT(*) FROM messages WHERE sender_id=? AND ring_now=1 AND created_at>?",
                (ctx.agent_id, in_seconds(-3600)),
            ) as cur:
                spent = await cur.fetchone()
            capped = bool(spent) and spent[0] >= NOW_PER_HOUR
            ring_now = not capped
        root = None
        if thread_root is not None:
            async with c.execute(
                "SELECT id, room_id, thread_root FROM messages WHERE id=?", (thread_root,)
            ) as cur:
                parent = await cur.fetchone()
            if parent is None or parent["room_id"] != room["id"]:
                raise HubError(422, "thread_root not found in this room")
            root = parent["thread_root"] or parent["id"]  # flatten replies-to-replies
        hop, chain, answers = await _compute_hop(
            c,
            room,
            root,
            ctx.agent_id,
            sender_kind,
            ctx.tier,
            ts,
            mentions,
            _is_anchor(kind, task, json.loads(data_json) if data_json else None),
            task or kind == "task",
        )
        # a new task in a group room that was handed on from another: its hop counts back-edges, not messages
        handed_on = answers is not None and (task or kind == "task") and room["kind"] != "dm"
        if hop >= HOP_LIMIT:
            raise _HopLimit(root, mention=answers is not None and not handed_on, chain=chain)
        if handed_on:
            if chain and limits_cfg.PAIR_LIMIT and hop > limits_cfg.PAIR_LIMIT:
                raise _PairLimit(chain, tasks=True)
        elif hop and chain and await _pair_paused(c, room["id"], chain, ctx.agent_id):
            raise _PairLimit(chain)
        cur = await c.execute(
            "INSERT INTO messages(id, room_id, sender_id, kind, body, data, thread_root, mentions, "
            "requires_ack, hop, created_at, expires_at, chain_id, caused_by, cc, everyone, ring_now)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                msg_id,
                room["id"],
                ctx.agent_id,  # stamped from the token, never from the request body
                kind,
                body,
                data_json,
                root,
                json.dumps(mentions) if mentions else None,
                int(requires_ack),
                hop,
                ts,
                expires,
                chain or msg_id,
                thread_root or answers,
                json.dumps(cc) if cc else None,
                int(everyone),
                int(ring_now),
            ),
        )
        seq = cur.lastrowid
        assert seq is not None
        # TASK-237: in this transaction, so no reader sees the message before it is held
        await quota.hold_new(
            c,
            seq=seq,
            message_id=msg_id,
            room_id=room["id"],
            room_kind=room["kind"],
            sender=ctx.agent_id,
            kind=kind,
            data=json.loads(data_json) if data_json else None,
            mentions=mentions,
            requires_ack=requires_ack,
        )
        if (
            owner_attention and attention.ON
        ):  # TASK-244: before commit, so the dispatcher finds the class
            cls, subject = owner_attention
            await attention.record(c, seq, cls, subject, None, ts, ring=True, source=ctx.agent_id)
        if att_ids:
            await atts.claim(c, ctx, room["id"], msg_id, att_ids)
        if task:
            said = ((json.loads(data_json) if data_json else {}).get("task") or {}).get(
                "title"
            )  # CARD-TRUTH: the board shows the title the sender wrote
            await c.execute(
                "INSERT INTO tasks(message_id, updated_at, title) VALUES (?,?,?)",
                (
                    msg_id,
                    ts,
                    said.strip()[:200] if isinstance(said, str) and said.strip() else None,
                ),
            )
        await audit(c, ctx.agent_id, "message.send", room["id"], {"id": msg_id, "seq": seq})
        # SEND-ONLY-FORWARD: after the attachments and the audit of the original, in the same transaction
        extra = await forward.apply(c, ctx, room, seq, explicit)
        # LAST: nothing that can fail comes after the row that says "this was sent"
        if client_msg_id:
            await c.execute(
                "DELETE FROM client_msgs WHERE created_at < ?", (in_seconds(-CLIENT_ID_KEEP_S),)
            )
            await c.execute(
                "INSERT INTO client_msgs(sender_id, client_msg_id, message_id, seq, hop, room_id, created_at) VALUES (?,?,?,?,?,?,?)",
                (ctx.agent_id, client_msg_id, msg_id, seq, hop, room["id"], ts),
            )
    if capped:
        extra = {**extra, "now_capped": True}
    for key, who in (
        ("mentioned_from_text", from_text),
        ("not_in_room", outside[:MAX_MENTIONS]),  # "@name" of somebody who is not told
        ("over_mention_limit", over),
    ):
        if who:
            extra = {**extra, key: who}
    if unread:
        names = ", ".join(unread[:MAX_MENTIONS])
        extra = {
            **extra,
            "mention_hint": f"Not mentioned: {names}. Names in an external sender's text are not read; put them in `mentions`.",
        }
    return {"id": msg_id, "seq": seq, "hop": hop, "room_id": room["id"], "created_at": ts, **extra}


async def _sent_committed(
    db: Database, sender_id: str, client_msg_id: str
) -> dict[str, Any] | None:
    """`_sent_before` for callers outside a transaction: a reader shows committed sends only. A send still in flight is not
    seen here; `_insert` asks again inside its write transaction, which settles two retries racing each other."""
    return await _sent_before(db, sender_id, client_msg_id)


async def _sent_before(db: Database, sender_id: str, client_msg_id: str) -> dict[str, Any] | None:
    r = await db.fetchone(
        "SELECT * FROM client_msgs WHERE sender_id=? AND client_msg_id=? AND created_at >= ?",
        (sender_id, client_msg_id, in_seconds(-CLIENT_ID_KEEP_S)),
    )
    if r is None:
        return None
    return {
        "id": r["message_id"],
        "seq": r["seq"],
        "hop": r["hop"],
        "room_id": r["room_id"],
        "created_at": r["created_at"],
        "duplicate": True,
    }


async def send_dm(
    db: Database, ctx: AuthContext, to_agent: str, body: str, **kw: Any
) -> dict[str, Any]:
    limits: Limits = kw["limits"]
    key = kw.get("client_msg_id")
    if (
        key
        and len(key) <= CLIENT_ID_MAX
        and "hub:send" in ctx.scopes
        and (first := await _sent_committed(db, ctx.agent_id, key))
    ):
        return first
    if not (kw.get("from_hub") or ctx.agent_id == "system"):
        reserved.check_data(kw.get("data"))  # before a room is created for a refused message
    await limits.guard_paused(db, ctx)  # pause and send budget both apply BEFORE a room exists
    await limits.peek_send(db, ctx)
    to_agent = await alias.resolve(
        db, to_agent
    )  # `duet` -> its agent id (TASK-121); the policy checks below see the real agent
    room = await rooms.ensure_dm(db, ctx, to_agent, limits)
    return await send_message(db, ctx, room["id"], body, **kw)


async def notify_committed(app_state: Any, db: Database, sent: dict[str, Any], sender: str) -> None:
    """After the write transaction has committed: tell the delivery layer (long-polls, streams,
    wake dispatcher) who has something new. Guarded until TASK-005's notifier is wired."""
    notifier = getattr(app_state, "notifier", None)
    if notifier is None or sent.get("duplicate"):  # a repeat rings nobody a second time
        return
    try:
        rows = await db.fetchall(
            "SELECT agent_id FROM members WHERE room_id=? AND agent_id != ?",
            (sent["room_id"], sender),
        )
        held = await quota.held(db, sent["seq"])  # TASK-237: nothing rings for what waits
        await notifier.publish(
            sent["room_id"], sent["seq"], [r["agent_id"] for r in rows if r["agent_id"] not in held]
        )
        for copy in sent.get("_forwarded", []):  # SEND-ONLY-FORWARD: the reader is rung as usual
            waits = await quota.held(db, copy["seq"])
            await notifier.publish(
                copy["room_id"], copy["seq"], [a for a in [copy["to"]] if a not in waits]
            )
        if line := sent.get("_unreachable", {}).get("seq"):
            await notifier.publish(sent["_unreachable"]["room_id"], line, [sender])
    except Exception:  # the message is already durable; never turn it into a client error
        log.exception("notify failed after commit", extra={"seq": sent["seq"]})


def _fts_phrase(q: str) -> str:
    """Quote user text as one FTS5 phrase so operators/columns in it are inert."""
    return '"' + q.replace('"', '""') + '"'


async def get_one(db: Database, ctx: AuthContext, message_id: str) -> dict[str, Any]:
    """TASK-224: one message by id for a member of its room; anyone else gets the same 404 as for an unknown id."""
    if "hub:read" not in ctx.scopes:
        await rooms.deny(db, ctx, "message.get", message_id, (403, "missing scope hub:read"))
    rows = await db.fetchall(
        ENVELOPE_SELECT
        + " JOIN members mem ON mem.room_id=m.room_id AND mem.agent_id=:me WHERE m.id=:id"
        " AND (m.expires_at IS NULL OR m.expires_at > :now)",
        {"me": ctx.agent_id, "id": message_id, "now": now()},
    )
    if not rows:
        raise HubError(404, "message not found")
    await forward.opened(db, ctx.agent_id)
    return (await reactions.attach(db, [to_envelope(rows[0])]))[0]


async def history(
    db: Database,
    ctx: AuthContext,
    room_ref: str | None,
    before: int | None = None,
    limit: int = 50,
    q: str | None = None,
    thread: str | None = None,  # a message id: its root and every reply
    task: str | None = None,  # a task id: the card, its thread and the room's messages that name it
) -> dict[str, Any]:
    if thread and task:
        raise HubError(422, "give thread or task, not both")
    await forward.opened(db, ctx.agent_id)
    anchor = None
    if ref := thread or task:
        anchor = await db.fetchone(
            "SELECT id, room_id, thread_root FROM messages WHERE id=?", (ref,)
        )
        if anchor is None or (
            ctx.tier != "owner"
            and await rooms.get_member(db, anchor["room_id"], ctx.agent_id) is None
        ):
            raise HubError(404, "message not found")  # the same answer for unknown and not mine
        if room_ref and (await rooms.get_room(db, room_ref, ctx))["id"] != anchor["room_id"]:
            raise HubError(422, "that message is in another room")
        room_ref = anchor["room_id"]
    if not room_ref:
        raise HubError(422, "give a room, or a thread or task id")
    if "hub:read" not in ctx.scopes:
        await rooms.deny(db, ctx, "message.history", room_ref, (403, "missing scope hub:read"))
    room = await rooms.get_room(db, room_ref, ctx)
    me = await rooms.get_member(db, room["id"], ctx.agent_id)
    if me is None and ctx.tier != "owner":
        await rooms.deny(db, ctx, "message.history", room["id"], (403, "not a member"))
    if me is None:  # owner reading a room they are not in: leave a trace
        async with db.write() as c:
            await audit(c, ctx.agent_id, "message.history.owner", room["id"], {"q": bool(q)})
    limit = max(1, min(limit, 100))
    sql = (
        ENVELOPE_SELECT + " WHERE m.room_id=:room AND (m.expires_at IS NULL OR m.expires_at > :now)"
    )
    params: dict[str, Any] = {"room": room["id"], "now": now(), "limit": limit}
    if anchor is not None:
        root = (anchor["thread_root"] or anchor["id"]) if thread else anchor["id"]
        linked = " OR json_extract(m.data, '$.task_id') = :root" if task else ""
        sql += f" AND (m.id = :root OR m.thread_root = :root{linked})"
        params["root"] = root
    if before is not None:
        sql += " AND m.seq < :before"
        params["before"] = before
    if q:
        sql += " AND m.seq IN (SELECT rowid FROM messages_fts WHERE messages_fts MATCH :q)"
        params["q"] = _fts_phrase(q)
    sql += " ORDER BY m.seq DESC LIMIT :limit"
    rows = await db.fetchall(sql, params)
    msgs = await reactions.attach(db, [to_envelope(r) for r in reversed(rows)])
    return {
        "messages": msgs,
        "next_before": msgs[0]["seq"] if len(msgs) == limit else None,
    }
