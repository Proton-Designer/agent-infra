# pyright: reportOptionalSubscript=false

"""The one stored wait of a card: a row in task_blockers. WHOSE turn it is (on_kind, on_id), and WHAT ends it (until_kind, until_id):
a card that completes, Ayman's answer to a question, a date; or nothing, and a person must say so.

A card is blocked when it is in progress or in review and has such a row (from review it stays in review: only the row says it waits, so
nothing a reviewer has re-run is lost). A card is PARKED when it is in the backlog and has one: on the team's lead, with a date on which
the lead looks at it again. Any change of a card's state closes its row, by any path (migration 075).

`clear` runs every minute and ends each wait whose end has become a fact, so a missed event or a restart heals itself. A wait on Ayman
ends by itself only through his own answer to the question that was asked with it (hub.teams.ask_owner, `card`): never through a card, a
date or a default. When what a card waits for is gone, the turn passes to the team's lead.

Every note the hub writes here starts with the hub's own words, never with something an agent wrote."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from hub.auth.deps import AuthContext
from hub.console import timefmt
from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import new_id, now
from hub.delivery import tasks as dtasks
from hub.limits import Limits, get_limits
from hub.messages import system_posts
from hub.rooms.errors import HubError
from hub.teams import common as cm

log = logging.getLogger("hub.blockers")

PARK_DAYS = 14
LIVE = "@live"  # on a card id, between `target` and `open_row`: the wait ends when that card is live, not merely complete
MAX_DAYS = 366
REASON_MAX = 500
LISTED = 10  # cards named in one message
OWNER_ENDS = 'a wait on Ayman ends only by his own answer: ask_owner(..., card="<this card>") makes the question and the wait together (or ties the question to the wait on him that is there)'
HUB = AuthContext(
    "system", "system", "owner", "permanent", None, frozenset({"hub:send", "hub:tasks"}), "sweep"
)
# what `:start` waits for, through stored waits and child cards: a card may not wait for anything that waits for it
_RING = (
    "WITH RECURSIVE w(id) AS (SELECT ? UNION SELECT b.until_id FROM task_blockers b JOIN w ON b.task_id=w.id"
    " WHERE b.resolved_at IS NULL AND b.until_kind='card' UNION SELECT t.message_id FROM tasks t JOIN w ON t.parent_id=w.id"
    " WHERE t.state NOT IN ('completed','failed','canceled')) SELECT 1 FROM w WHERE id=?"
)


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def date(value: Any, at: datetime | None = None) -> str:
    """A date a wait ends on, as it is stored."""
    at = at or datetime.now(UTC)
    try:
        text = str(value).strip()
        d = timefmt.day_given(text) or datetime.fromisoformat(text.replace("Z", "+00:00"))
        d = d if d.tzinfo else d.replace(tzinfo=UTC)
        ok = at < d <= at + timedelta(days=MAX_DAYS)
    except (ValueError, OverflowError):
        raise HubError(422, "a date is ISO-8601, such as 2027-01-15 or 2027-01-15T09:00Z") from None
    if not ok:
        raise HubError(422, f"the date must lie ahead, at most {MAX_DAYS} days")
    return _iso(d)


def until_words(kind: str | None, ref: str | None) -> str:
    """What ends a wait, for a note on the card: he reads those too."""
    if not kind:
        return ""
    if kind == "date":
        return f" until {timefmt.at12(ref)}"
    bare = str(ref).removesuffix(LIVE)
    return f" until {kind} {bare}" + (" is live" if bare != ref else "")


async def no_ring(c: Any, waits: str, for_: str) -> None:
    """Refuse that the card `waits` waits for the card `for_`, inside the caller's transaction."""
    async with c.execute(_RING, (for_.removesuffix(LIVE), waits)) as cur:
        if await cur.fetchone() is not None:
            raise HubError(409, "that card already waits for this one (or is this one)")


# NIGHT-13: how the reason of a "same defect twice" block begins. A heir's copy begins with why the lead is gone, so it is no longer one
SAME_TWICE = "same defect twice: "


def decided_by(lead: str) -> str:
    return f"same defect twice: {lead} decides; it is with them"


async def lead_decides(c: Any, ctx: AuthContext, task_id: str) -> str:
    """The team's lead, when the card's open block is a "same defect twice" one that this caller may not end: only that lead and Ayman
    do. "" otherwise, and when the lead is gone: nothing stays stuck for good. Inside the caller's transaction."""
    async with c.execute(
        "SELECT m.lead_agent_id AS lead FROM task_blockers b JOIN tasks t ON t.message_id=b.task_id JOIN teams m ON m.id=t.team_id"
        " JOIN agents a ON a.id=m.lead_agent_id AND a.revoked_at IS NULL"
        " WHERE b.task_id=? AND b.resolved_at IS NULL AND instr(b.reason, ?)=1",
        (task_id, SAME_TWICE),
    ) as cur:
        row = await cur.fetchone()
    return "" if row is None or ctx.agent_id == row["lead"] or cm.is_owner(ctx) else row["lead"]


async def alive(db: Database, agent_id: str | None) -> bool:
    return bool(agent_id) and bool(
        await db.fetchone("SELECT 1 FROM agents WHERE id=? AND revoked_at IS NULL", (agent_id,))
    )


async def target(
    db: Database,
    ctx: AuthContext,
    r: Any,
    on_kind: str,
    on_id: str,
    until: Any,
    *,
    written: bool = False,
) -> tuple[str, str, str | None, str | None]:
    """(on_kind, on_id, until_kind, until_id) of what a caller asked to block the card `r` on. on_kind `card` and `date` are short for
    "that card's holder, until it completes" and "nobody, until that date"."""
    from hub.teams import pipeline

    if on_kind in ("card", "date"):
        if until is not None and not (on_kind == "card" and until == f"live:{on_id}"):
            raise HubError(422, "a card or a date is itself what ends the wait: leave until out")
        until = until or f"{on_kind}:{on_id}"
    elif on_kind == "ask":
        raise HubError(422, OWNER_ENDS)
    if until is None:
        return on_kind, on_id, None, None
    kind, _, ref = str(until).partition(":")
    if kind == "ask" or on_kind == "owner":
        raise HubError(422, OWNER_ENDS)
    if kind == "date":
        ref = date(ref)
        me = r["assignee_id"] or ctx.agent_id
        return ("agent", me, kind, ref) if on_kind == "date" else (on_kind, on_id, kind, ref)
    if kind not in ("card", "live"):
        raise HubError(422, "until is card:<id>, live:<id> or date:<ISO-8601>")
    live, kind = kind == "live", "card"
    other = await pipeline.get_task(db, ctx, ref, lite=True)  # 404 for a card the caller cannot see
    # `written`: the waiting card exists already, so a wait that is over by now is written all the same and the next look ends it
    if live and not written and await is_live(db, ref):
        raise HubError(409, "that card is already live: there is nothing to wait for")
    if live and not written and other["state"] in ("canceled", "failed"):
        raise HubError(409, f"that card is {other['state']}: it will not be live")
    if live:
        ref += LIVE
    elif other["stage"] == "complete" and not written:
        raise HubError(409, f"that card is already {other['state']}: there is nothing to wait for")
    if on_kind != "card":
        return on_kind, on_id, kind, ref
    team = await cm.team_row(db, other["team_id"])
    for who in (other["assignee_id"], team["lead_agent_id"]):
        if await alive(db, who):
            return "agent", who, kind, ref
    return "team", other["team_id"], kind, ref


async def close(c: Any, task_id: str, actor: str, ts: str) -> str | None:
    """End the card's open wait in the name of whoever moves the card (the trigger would write `system`), inside the caller's
    transaction. The kind it waited on, or None."""
    async with c.execute(
        "SELECT id, on_kind FROM task_blockers WHERE task_id=? AND resolved_at IS NULL", (task_id,)
    ) as cur:
        b = await cur.fetchone()
    if b is None:
        return None
    await c.execute(
        "UPDATE task_blockers SET resolved_at=?, resolved_by=? WHERE id=?", (ts, actor, b["id"])
    )
    return b["on_kind"]


async def open_row(
    c: Any,
    task_id: str,
    actor: str,
    on: tuple[str, str],
    reason: str,
    until: tuple[str | None, str | None],
    ts: str,
    *,
    told: bool,
) -> str:
    """`told`: nobody is to be notified of it (they know, or it is nobody's turn)."""
    bid = new_id()
    kind, ref = until
    live = bool(ref) and str(ref).endswith(LIVE)
    await c.execute(
        "INSERT INTO task_blockers(id, task_id, on_kind, on_id, reason, created_by, created_at, notified_at, voice_notified_at,"
        " until_kind, until_id, until_live) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (bid, task_id, *on, reason[:REASON_MAX], actor, ts, ts if told else None, ts if told else None, kind,
         str(ref).removesuffix(LIVE) if live else ref, int(live)),
    )  # fmt: skip
    return bid


# ------------------------------------------------------------------------------------------------ parking
async def park_in(
    c: Any,
    r: Any,
    lead: str | None,
    actor: str,
    reason: str,
    until: str,
    by: str = "park",
    waits: str | None = None,
) -> dict[str, Any] | None:
    """Inside the caller's transaction: the card `r` (as it was read, with its open row `waits`) back to the backlog, with an open row on
    the lead. None when it was moved, given away, blocked or unblocked meanwhile."""
    ts, k = now(), r["message_id"]
    async with c.execute(
        "SELECT 1 FROM tasks WHERE message_id=? AND state=? AND assignee_id IS ?"
        " AND (SELECT b.id FROM task_blockers b WHERE b.task_id=message_id AND b.resolved_at IS NULL) IS ?",
        (k, r["state"], r["assignee_id"], waits),
    ) as cur:
        if await cur.fetchone() is None:
            return None
    waited = await close(c, k, actor, ts)
    await c.execute(
        "UPDATE tasks SET state='submitted', updated_at=?, claimed_at=NULL, blocked_since=NULL WHERE message_id=?",
        (ts, k),
    )
    on = ("agent", lead or r["assignee_id"] or actor)
    await open_row(c, k, actor, on, reason, ("date", until), ts, told=True)
    note = f"parked until {timefmt.on12(until)}: {reason}"
    was = {"unblocked": waited} if waited and r["state"] != "submitted" else {}
    await audit(c, actor, "task.stage", k, {"from": r["state"], "to": "submitted", "note": note, "by": by} | was)  # fmt: skip
    return await dtasks._record_update(c, k, actor, "submitted", note, None)  # noqa: SLF001


async def park(
    db: Database,
    state: Any,
    ctx: AuthContext,
    r: Any,
    team: Any,
    note: str | None,
    until: Any = None,
    *,
    check: dtasks.Check | None = None,
) -> None:
    """Not now: from in progress, blocked or review (or parked, for another date) to the backlog, by its holder or the lead."""
    from hub.teams import pipeline

    if not (
        cm.sees_all(ctx) or await cm.is_lead(db, ctx, team) or r["assignee_id"] == ctx.agent_id
    ):
        raise HubError(403, "only its holder, the lead, a director or the owner can park a card")
    reason = (note or "").strip()
    if not reason:
        raise HubError(422, "say why it is parked (note)")
    when = date(until) if until else _iso(datetime.now(UTC) + timedelta(days=PARK_DAYS))
    await get_limits(state).guard_paused(db, ctx)
    async with db.write() as c:
        if check:
            await check(c)
        if lead := await lead_decides(c, ctx, r["message_id"]):
            raise HubError(409, decided_by(lead))
        posted = await park_in(
            c, r, team["lead_agent_id"], ctx.agent_id, reason, when, waits=r["b_id"]
        )
        if posted is None:
            raise HubError(409, "the card moved meanwhile; look again")
    await _moved(db, state, r, "backlog", pipeline.stage_of(r["state"], bool(r["on_kind"])), posted, ctx.agent_id)  # fmt: skip


async def _moved(
    db: Database, state: Any, r: Any, to: str, was: str, posted: dict[str, Any], actor: str
) -> None:
    if state is None:
        return
    await dtasks._announce(db, state.notifier, actor, posted)  # noqa: SLF001
    await cm.emit(
        state, db, "task.stage",
        {"task_id": r["message_id"], "team_id": r["team_id"], "stage": to, "from_stage": was, "assignee_id": r["assignee_id"]},
        r["team_id"],
    )  # fmt: skip


# ------------------------------------------------------------------------------------------------ a question about a card
async def check_ask(db: Database, ctx: AuthContext, task_id: str) -> Any:
    """The card a question to Ayman is about, if the asker may make it wait for his answer: its own, being worked on, and not blocked,
    unless it waits on Ayman already with no question to answer: then this question joins that wait."""
    from hub.teams import pipeline

    r, _ = await pipeline._load(db, ctx, task_id)  # noqa: SLF001
    cm.need_tasks(ctx)
    if r["assignee_id"] != ctx.agent_id:
        raise HubError(403, "card: only a card you hold can wait for his answer to you")
    if r["state"] not in ("working", "input_required", "review"):
        raise HubError(409, "card: start it before it waits for an answer")
    if r["on_kind"] and not (r["on_kind"] == "owner" and r["until_kind"] is None):
        raise HubError(
            409,
            "card: it already waits for something else (another question, a card, a date, somebody): unblock it first, or ask without card",
        )
    return r


async def wait_for_ask(
    c: Any, r: Any, actor: str, ask_id: str, question: str, ts: str
) -> dict[str, Any] | None:
    """Inside the transaction that stores the question. Not notified: the question itself is what he hears of. None when the card
    waited on him already: that wait now ends with his answer, and nothing about the card changed."""
    k = r["message_id"]
    if r["on_kind"]:
        cur = await c.execute(
            "UPDATE task_blockers SET until_kind='ask', until_id=? WHERE id=? AND resolved_at IS NULL AND until_kind IS NULL",
            (ask_id, r["b_id"]),
        )
        if cur.rowcount != 1:
            raise HubError(409, "card: it moved meanwhile; look again")
        await audit(c, actor, "task.block", k, {"on_kind": "owner", "on_id": "ayman", "ask": ask_id})  # fmt: skip
        return None
    await start_wait(c, r, ts)
    await open_row(c, k, actor, ("owner", "ayman"), question, ("ask", ask_id), ts, told=True)
    await audit(c, actor, "task.block", k, {"on_kind": "owner", "on_id": "ayman", "ask": ask_id})
    return await dtasks._record_update(  # noqa: SLF001
        c,
        k,
        actor,
        "input_required",
        f"blocked on ayman: {question}",
        None,
        extra={"not_him": True},
    )


async def start_wait(c: Any, r: Any, ts: str) -> None:
    """The state a card waits in: input_required, or review if that is where it is. Inside the caller's transaction, before its row. (Its
    task_update says input_required either way: that is what "blocked" reads as, and in review it is no new hand-in.)"""
    k = r["message_id"]
    async with c.execute(
        "SELECT state, EXISTS (SELECT 1 FROM task_blockers b WHERE b.task_id=message_id AND b.resolved_at IS NULL) AS waits"
        " FROM tasks WHERE message_id=?",
        (k,),
    ) as cur:
        row = await cur.fetchone()
    state = row["state"]
    if row["waits"]:
        raise HubError(409, "task already has an open blocker; unblock it first")
    if state not in ("working", "input_required", "review"):
        raise HubError(409, f"cannot block a task that is {state}")
    to = "review" if state == "review" else "input_required"
    await c.execute(
        "UPDATE tasks SET state=?, updated_at=?, blocked_since=? WHERE message_id=?",
        (to, ts, ts, k),
    )


# ------------------------------------------------------------------------------------------------ what ends by itself
async def clear(db: Database, state: Any, ask_id: str | None = None) -> list[str]:
    """Every wait whose end is now a fact ends; every turn of somebody who is gone passes on. `ask_id`: only the card of that question."""
    if await Limits.is_paused(db):
        return []
    if ask_id is None:  # NIGHT-4: the second pass over waits on the owner, beside this sweep
        from hub.console import blocker_pass

        blocker_pass.start(db, state)
    rows = await db.fetchall(
        "SELECT b.*, t.state AS mine, t.assignee_id, t.team_id, m.lead_agent_id AS lead, m.status AS team_status FROM task_blockers b"
        " JOIN tasks t ON t.message_id=b.task_id JOIN teams m ON m.id=t.team_id WHERE b.resolved_at IS NULL"
        " AND t.state IN ('input_required','review') AND m.status != 'archived' AND (? IS NULL OR (b.until_kind='ask' AND b.until_id=?))",
        (ask_id, ask_id),
    )
    done: list[str] = []
    passed: dict[str, list[tuple[Any, str, bool]]] = {}
    for b in rows:
        try:
            ended, gone, keep = await _look(db, b)
            if ended and b["team_status"] != "running":
                continue  # as for a turn (_heir): nobody of a team that does not run is told, and it is still so when it runs again
            if ended:
                await _end(db, state, b, ended)
                done.append(b["task_id"])
            elif gone and (heir := await _heir(db, b, keep)):
                passed.setdefault(heir, []).append((b, gone, keep))
        except HubError as e:
            # 409: somebody was quicker, and what the card waits for now is another wait
            if e.status_code != 409:
                log.exception("wait not cleared", extra={"task": b["task_id"]})
        except Exception:  # noqa: BLE001  one card never holds up the others: the next minute tries again
            log.exception("wait not cleared", extra={"task": b["task_id"]})
    for heir, theirs in passed.items():
        try:
            done += await _pass_on(db, state, heir, theirs)
        except Exception:  # noqa: BLE001  as above
            log.exception("turn not passed on", extra={"to": heir})
    return done


async def _look(db: Database, b: Any) -> tuple[str, str, bool]:
    """(why the wait has ended, else ""; why nobody has the turn any more, else ""; does what ends it still stand)."""
    kind, ref = b["until_kind"], b["until_id"]
    if b["on_kind"] == "owner":  # nothing but his own answer to the question asked with it
        x = kind == "ask" and await db.fetchone(
            "SELECT 1 FROM owner_asks WHERE id=? AND answered_by='ayman'", (ref,)
        )
        return (f"cleared: Ayman answered ask {ref}" if x else ""), "", True
    if kind == "date" and ref <= _iso(datetime.now(UTC)):
        return f"cleared: {timefmt.at12(ref)} has come", "", True
    if kind == "card" and b["until_live"] and await is_live(db, ref):
        return f"cleared: card {ref} is live", "", True
    if kind == "card":
        x = await db.fetchone("SELECT state FROM tasks WHERE message_id=?", (ref,))
        if x is None or x["state"] in ("canceled", "failed"):
            return "", f"card {ref} was {x['state'] if x else 'removed'}, not finished", False
        if x["state"] == "completed" and not b["until_live"]:
            return f"cleared: card {ref} is complete", "", True
    if b["on_kind"] == "agent" and not await alive(db, b["on_id"]):
        return "", f"{b['on_id']} is gone (revoked or expired)", True
    if b["on_kind"] == "team" and not await db.fetchone(
        "SELECT 1 FROM teams WHERE id=? AND status != 'archived'", (b["on_id"],)
    ):
        return "", f"team {b['on_id']} is archived", True
    return "", "", True


async def is_live(db: Database, card: str) -> bool:
    """A card with work on a branch of its own: that work is in what is live (the same test that completes cards). A card with none:
    it is complete. While a deploy is being checked, what is live is not known: not yet."""
    from hub.teams import derive, truth  # derive moves cards through this module

    x = await db.fetchone("SELECT state FROM tasks WHERE message_id=?", (card,))
    if x is None or x["state"] in ("canceled", "failed"):
        return False
    r = await db.fetchone(
        "SELECT repo, tip, worked_tip FROM card_branches WHERE task_id=? ORDER BY updated_at DESC, rowid DESC LIMIT 1",
        (card,),
    )
    if r is None or r["worked_tip"] != r["tip"] or r["repo"] not in await truth.repos(db):
        return x["state"] == "completed"
    head = await derive.heads(r["repo"], False)
    if head is None:
        return False
    return await derive.landed(r["repo"], r["tip"], head.live or head.main)


async def wait_new(db: Database, state: Any, ctx: AuthContext, task_id: str, after: str) -> None:
    """A card that was just written and starts after another: blocked at once, with nobody to ring. `after` is <card> or live:<card>."""
    live = after.startswith("live:")
    ref = after.removeprefix("live:").removeprefix("card:")
    on_kind, on_id, kind, until = await target(db, ctx, None, "card", ref, f"live:{ref}" if live else None, written=True)  # fmt: skip
    ts = now()
    async with db.write() as c:
        await no_ring(c, task_id, str(until))
        # the card could be claimed from the moment it was posted: it waits all the same, but not one that ended or was blocked since
        cur = await c.execute(
            "UPDATE tasks SET state='input_required', updated_at=?, blocked_since=? WHERE message_id=? AND state IN ('submitted','working')",
            (ts, ts, task_id),
        )
        if cur.rowcount != 1:
            return
        await open_row(c, task_id, ctx.agent_id, (on_kind, on_id), f"starts after card {ref}" + (" is live" if live else ""), (kind, until), ts, told=True)  # fmt: skip
        await audit(c, ctx.agent_id, "task.block", task_id, {"on_kind": on_kind, "on_id": on_id, "until": f"{kind}:{until}"})  # fmt: skip


async def check_after(db: Database, ctx: AuthContext, after: str) -> None:
    """Refuse a card that cannot wait for `after`, before the card exists."""
    live = after.startswith("live:")
    ref = after.removeprefix("live:").removeprefix("card:")
    await target(db, ctx, None, "card", ref, f"live:{ref}" if live else None)


async def _end(db: Database, state: Any, b: Any, why: str) -> None:
    from hub.teams import pipeline

    asker = None
    if b["until_kind"] == "ask":  # his answer has reached the asker as his own message
        asker = await db.fetchone("SELECT asker_id FROM owner_asks WHERE id=?", (b["until_id"],))
    quiet = asker is not None and asker["asker_id"] == b["assignee_id"]
    await pipeline.unblock_task(db, state, HUB, b["task_id"], why, quiet=quiet, only=b["id"])


async def _heir(db: Database, b: Any, keep: bool) -> str | None:
    """Who has the turn when nobody has it any more: the team's lead, else the card's holder. Nobody, in a team that does not run: its
    lead is not woken for it, and the minute after the team runs again finds the same thing."""
    if b["team_status"] != "running":
        return None
    heir = b["lead"] if await alive(db, b["lead"]) else b["assignee_id"]
    if not await alive(db, heir) or (heir == b["on_id"] and keep):
        return None
    return heir


async def _pass_on(
    db: Database, state: Any, heir: str, cards: list[tuple[Any, str, bool]]
) -> list[str]:
    """The cards stay blocked, on `heir` from now on, who is told of all of them in one message: one agent that goes can leave many."""
    done, lines = [], []
    told: list[tuple[str, str, Any]] = []
    async with db.write() as c:
        for b, gone, keep in cards:
            ts, k = now(), b["task_id"]
            cur = await c.execute(
                "UPDATE task_blockers SET resolved_at=?, resolved_by='system' WHERE id=? AND resolved_at IS NULL",
                (ts, b["id"]),
            )
            if cur.rowcount != 1:
                continue  # it ended meanwhile
            until = (
                (b["until_kind"], f"{b['until_id']}{LIVE if b['until_live'] else ''}")
                if keep and b["until_kind"]
                else (None, None)
            )
            reason = f"{gone}; it said: {b['reason']}"
            await open_row(c, k, "system", ("agent", heir), reason, until, ts, told=True)
            await audit(c, "system", "task.block", k, {"on_kind": "agent", "on_id": heir, "was": b["on_id"]})  # fmt: skip
            rest = f" It still ends by itself with {until[0]} {until[1]}." if until[0] else ""
            done.append(k)
            lines.append(f"card {k} is blocked, and {gone}.{rest}")
            holder = b["assignee_id"]
            if b["until_kind"] == "card" and not keep and holder and holder != heir:
                said = f"Card {k} stays blocked: {gone}. It does not start by itself; {heir} decides what happens to it."
                told.append(
                    (
                        holder,
                        *await system_posts.insert_agent(
                            c, holder, said, {"kind": "blocker_given_up", "cards": [k]}
                        ),
                    )
                )
        if not done:
            return []
        more = len(lines) - LISTED
        text = (
            f"Your turn: {lines[0]}"
            if len(lines) == 1
            else f"Your turn, {len(lines)} cards:\n"
            + "\n".join(f"- {x}" for x in lines[:LISTED])
            + (f"\n- and {more} more: list_pipeline, stage blocked" if more > 0 else "")
            + "\nFor each:"
        )
        text += " Say what it waits for now (unblock it and block it again), let it go on (unblock_task), park it or cancel it."
        data = {"kind": "blocker_passed", "cards": done[:20]}
        room, seq = await system_posts.insert_agent(c, heir, text, data)
    notifier = getattr(state, "notifier", None)
    if notifier is not None and seq is not None:
        await notifier.publish(room, seq, [heir])
        for who, their_room, their_seq in told:
            if their_seq is not None:
                await notifier.publish(their_room, their_seq, [who])
    return done
