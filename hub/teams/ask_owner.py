"""TASK-241 (Comms v2 §7.4): ask_owner(question, options, default, deadline). An agent never waits for ever on Ayman.

The question goes to Ayman only (his Needs-you, and an owner-only system line so his phone hears of it). His one tap in the
console is the answer and reaches the asker as HIS message (owner_verified). At the deadline the asker's own default applies and
the asker is told by `system`: that is not Ayman, approves nothing, and says so.

Trust: only the console route behind his session records `answered_by='ayman'`. The words under his name are one of the options
exactly as they were shown to him (printable, one line, never changed after the question is stored); the question is not quoted.

HUB_ASK_OWNER=1 offers the tool. The deadline sweep always runs, so a question asked while it was on still ends."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import unicodedata
from datetime import UTC, datetime, timedelta
from typing import Any

from hub import alive, clockguard
from hub.auth import scopes as sc
from hub.auth.deps import AuthContext
from hub.console import timefmt
from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import new_id
from hub.limits import Limits, get_limits
from hub.messages import attention, system_posts
from hub.rooms.errors import HubError

log = logging.getLogger("hub.ask_owner")

ON = os.environ.get("HUB_ASK_OWNER", "") in ("1", "true", "on")
OWNER = "ayman"
MAX_QUESTION, MAX_OPTION = 500, 80
MIN_OPTIONS, MAX_OPTIONS = 2, 5
MAX_MINUTES = 7 * 24 * 60
MAX_OPEN = 3  # per agent
MAX_PER_HOUR = 10  # per agent, answered or not
SWEEP_S = 15
UNDELIVERABLE = "undeliverable"
# over `b` (task_blockers): this card waits for his answer to a question that is still open
PENDING_SQL = "(COALESCE(b.until_kind,'')='ask' AND EXISTS (SELECT 1 FROM owner_asks o WHERE o.id=b.until_id AND o.answered_at IS NULL))"


def _iso(d: datetime) -> str:
    return d.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def hhmm(ts: str) -> str:
    return timefmt.wd12(ts)


def _line(value: Any, what: str, limit: int) -> str:
    """One printable line: nothing Ayman could not see on the button can travel under his name."""
    if not isinstance(value, str):
        raise HubError(422, f"{what} must be text")
    text = value.strip()
    if not 1 <= len(text) <= limit:
        raise HubError(422, f"{what}: 1-{limit} characters")
    if any(
        unicodedata.category(ch)[0] == "C" or unicodedata.category(ch) in ("Zl", "Zp")
        for ch in text
    ):
        raise HubError(422, f"{what}: one line of printable characters")
    return text


async def create(
    db: Database,
    state: Any,
    ctx: AuthContext,
    question: str,
    options: list[str],
    default: str,
    deadline_minutes: int,
    now: datetime | None = None,
    reply: str | None = None,  # set: the asker reads the answer itself and no message is sent
    card: str
    | None = None,  # a card of the asker's that waits for his answer: question and wait are one need, made together and told once
) -> dict[str, Any]:
    if not ON:
        raise HubError(404, "ask_owner is off on this hub")
    if "hub:send" not in ctx.scopes:
        raise HubError(403, "missing scope hub:send")
    if ctx.agent_id in (OWNER, "system"):
        raise HubError(422, "this is for agents asking Ayman")
    await get_limits(state).guard_paused(db, ctx)
    asked = _line(question, "question", MAX_QUESTION)
    if not isinstance(options, list) or not MIN_OPTIONS <= len(options) <= MAX_OPTIONS:
        raise HubError(422, f"options: {MIN_OPTIONS}-{MAX_OPTIONS}")
    choices = [_line(o, "each option", MAX_OPTION) for o in options]
    if len({c.casefold() for c in choices}) != len(choices):
        raise HubError(422, "options must differ")
    fallback = _line(default, "default", MAX_OPTION)
    if fallback not in choices:
        raise HubError(422, "default must be one of the options")
    if not 1 <= deadline_minutes <= MAX_MINUTES:
        raise HubError(422, f"deadline_minutes: 1-{MAX_MINUTES}")
    from hub.teams import blockers  # lazy: the pipeline sits above this module

    about = None
    if card:
        if (
            reply is not None
        ):  # a permission prompt: a yes to a command is not an answer about a card
            raise HubError(422, "a permission question is about no card")
        about = await blockers.check_ask(db, ctx, card)
    now = now or datetime.now(UTC)
    ask_id, deadline = new_id(), _iso(now + timedelta(minutes=deadline_minutes))
    async with db.write() as c:
        async with (
            c.execute(
                "SELECT COALESCE(SUM(answered_at IS NULL), 0) AS open, COALESCE(SUM(created_at > ?), 0) AS recent"
                " FROM owner_asks WHERE asker_id=? AND (COALESCE(reply_message_id, '') = ?) = ?",  # permission prompts apart
                (_iso(now - timedelta(hours=1)), ctx.agent_id, reply or "hook", reply is not None),
            ) as cur
        ):
            have = await cur.fetchone()
        assert have is not None  # an aggregate always returns a row
        if have["open"] >= MAX_OPEN:
            raise HubError(
                429, f"you already have {MAX_OPEN} open questions: wait for an answer or a default"
            )
        if have["recent"] >= MAX_PER_HOUR:
            raise HubError(429, f"at most {MAX_PER_HOUR} questions an hour")
        await c.execute(
            "INSERT INTO owner_asks(id, asker_id, question, options, default_option, deadline, created_at,"
            " reply_message_id) VALUES (?,?,?,?,?,?,?,?)",
            (
                ask_id,
                ctx.agent_id,
                asked,
                json.dumps(choices),
                fallback,
                deadline,
                _iso(now),
                reply,
            ),
        )
        # ids and time only: the question itself is shown on his Needs-you card, from the row above
        seq = await system_posts.dispatch_owner(
            c,
            f"{ctx.agent_id} asks you a question (ask {ask_id}); its default applies {hhmm(deadline)}. Answer on Home.",
            {"alert": "owner_ask", "ask_id": ask_id, "agent": ctx.agent_id},
            at=_iso(now),
            cls=attention.QUESTION,  # TASK-244: a question with a deadline may push
            subject=f"ask:{ask_id}:{about['message_id']}" if about else f"ask:{ask_id}",
            source=ctx.agent_id,
            deadline=deadline,
        )
        await audit(c, ctx.agent_id, "owner.ask", ask_id, {"options": len(choices)})
        posted = about and await blockers.wait_for_ask(
            c, about, ctx.agent_id, ask_id, asked, _iso(now)
        )
    await system_posts.published(getattr(state, "notifier", None), system_posts.OWNER_ROOM, seq)
    if about and posted:
        await blockers._moved(db, state, about, "blocked", "review" if about["state"] == "review" else "in_progress", posted, ctx.agent_id)  # noqa: SLF001  # fmt: skip
    return {
        "ask_id": ask_id,
        "deadline": deadline,
        "default": fallback,
        **(
            {"card": f"{card} is blocked until he answers; your default does not unblock it"}
            if card
            else {}
        ),
        "next": "do not wait: carry on with other work. The answer, or your default at the deadline, arrives as a message.",
    }


async def open_asks(db: Database, now: datetime | None = None) -> list[dict[str, Any]]:
    """For Ayman's own page only."""
    rows = await db.fetchall(
        "SELECT o.*, a.trust_tier, (SELECT t.title FROM task_blockers b JOIN tasks t ON t.message_id=b.task_id WHERE b.until_kind='ask'"
        " AND b.until_id=o.id LIMIT 1) AS card_title FROM owner_asks o JOIN agents a ON a.id=o.asker_id"
        " WHERE o.answered_at IS NULL AND o.deadline > ? ORDER BY o.deadline LIMIT 20",
        (_iso(now or datetime.now(UTC)),),
    )
    return [{**dict(r), "options": json.loads(r["options"])} for r in rows]


HOOK_GONE_S = 15.0  # the permission hook reads its question every 3 s (2 s timeout): this silent, it stopped waiting


def hook_seen(state: Any, ask_id: str) -> None:
    """The hook that asked has just asked or read: it is still waiting. In memory: a hub restart ends every waiting hook anyway."""
    seen = getattr(state, "hook_seen", None)
    if seen is None:
        seen = state.hook_seen = {}
    now = time.monotonic()
    for k in [k for k, at in seen.items() if now - at > 3600]:
        del seen[k]
    seen[ask_id] = now


def _hook_waiting(state: Any, ask_id: str) -> bool:
    at = getattr(state, "hook_seen", {}).get(ask_id)
    return at is not None and time.monotonic() - at <= HOOK_GONE_S


async def answer(
    db: Database,
    state: Any,
    ctx: AuthContext,
    ask_id: str,
    choice: int,
    now: datetime | None = None,
) -> None:
    """Ayman's tap. `ctx` comes from the console's own session check; nothing else records an answer as his."""
    if ctx.agent_id != OWNER or ctx.tier != "owner":
        raise HubError(403, "only Ayman answers")
    now = now or datetime.now(UTC)
    row = await db.fetchone(
        "SELECT options, reply_message_id FROM owner_asks WHERE id=?", (ask_id,)
    )
    if row is None:
        raise HubError(404, "no such question")
    choices = json.loads(row["options"])
    if not 0 <= choice < len(choices):
        raise HubError(422, "no such option")
    if row["reply_message_id"] == "hook" and not _hook_waiting(state, ask_id):
        # nobody is reading any more: the tap allows nothing and is not recorded as an answer
        async with db.write() as c:
            await c.execute(
                "UPDATE owner_asks SET answer=default_option, answered_by='default', answered_at=?"
                " WHERE id=? AND answered_at IS NULL",
                (_iso(now), ask_id),
            )
    async with db.write() as c:
        cur = await c.execute(
            "UPDATE owner_asks SET answer=?, answered_by='ayman', answered_at=? WHERE id=? AND answered_at IS NULL"
            " AND deadline > ?",
            (choices[choice], _iso(now), ask_id, _iso(now)),
        )
        if cur.rowcount:
            await audit(c, ctx.agent_id, "owner.answer", ask_id, {"option": choice})
    if cur.rowcount:
        await deliver(db, state, ask_id)
        from hub.teams import blockers  # lazy, as in create

        await blockers.clear(db, state, ask_id)  # the card that waited for exactly this goes on
        return
    # nothing was recorded as his answer. If his default beat him to it, keep the tap so Home can say it was not sent
    async with db.write() as c:
        late = await c.execute(
            "UPDATE owner_asks SET late_choice=?, late_at=? WHERE id=? AND COALESCE(answered_by,'default')='default'",
            (choices[choice], _iso(now), ask_id),
        )
        if late.rowcount:
            await audit(c, ctx.agent_id, "owner.answer_late", ask_id, {"option": choice})
    if late.rowcount:
        await sweep(db, state, now)  # the deadline may have passed a moment before the sweep ran
    raise HubError(409, "already answered, or its default has applied")


async def late_taps(db: Database, now: datetime | None = None) -> list[dict[str, Any]]:
    """Taps of the last day that came too late, with the words to show him. For Ayman's own page only."""
    since = _iso((now or datetime.now(UTC)) - timedelta(days=1))
    rows = await db.fetchall(
        "SELECT * FROM owner_asks WHERE late_at > ? ORDER BY late_at DESC LIMIT 5", (since,)
    )
    out = []
    for r in rows:
        what = (
            f"the default “{r['answer']}” had already applied at {hhmm(r['answered_at'])}"
            if r["answered_by"] == "default"
            else f"the deadline passed at {hhmm(r['deadline'])}; “{r['default_option']}” applies when the hub resumes"
        )
        text = f"Too late: {what}. Your tap “{r['late_choice']}” was not sent."
        if r["reply_message_id"] == "hook":
            text = (
                f"Expired: nothing was allowed. Your tap “{r['late_choice']}” came after the session stopped waiting;"
                " it asks at its terminal, or was told no if nobody was at the desk."
            )
        out.append({**dict(r), "text": text})
    return out


def _voice(by: str) -> AuthContext:
    if by == "ayman":
        return AuthContext(OWNER, "human", "owner", "permanent", None, sc.ALL_SCOPES, "ask_owner")
    return AuthContext("system", "system", "owner", "permanent", None, sc.ALL_SCOPES, "system")


async def deliver(db: Database, state: Any, ask_id: str) -> bool:
    """Tell the asker. Safe to repeat: the send is keyed on the question, so it lands once."""
    from hub.messages import service as messages

    r = await db.fetchone("SELECT * FROM owner_asks WHERE id=?", (ask_id,))
    if r is None or r["answered_at"] is None or r["reply_message_id"] is not None:
        return False
    gone = await db.fetchone(
        "SELECT 1 FROM agents WHERE id=? AND (revoked_at IS NOT NULL OR (expires_at IS NOT NULL AND expires_at <= ?))",
        (r["asker_id"], _iso(datetime.now(UTC))),
    )
    mid = UNDELIVERABLE
    if gone is None:
        by_owner = r["answered_by"] == "ayman"
        body = (
            f'Answer to your question (ask {ask_id}): "{r["answer"]}"'
            if by_owner
            else f'default applied: "{r["answer"]}" (no answer by {hhmm(r["deadline"])}), ask {ask_id}. '
            "This is your own default: Ayman did not answer and approved nothing."
        )
        waiting = await db.fetchone(
            "SELECT task_id FROM task_blockers WHERE until_kind='ask' AND until_id=? AND resolved_at IS NULL",
            (ask_id,),
        )
        if waiting and not by_owner:
            body += f" Card {waiting['task_id']} still waits on him: go on with the default by unblocking it yourself (he will hear of it), or ask again."
        try:
            sent = await messages.send_dm(
                db,
                _voice(r["answered_by"]),
                r["asker_id"],
                body,
                data={
                    "kind": "answer",
                    "ask_id": ask_id,
                    "answer": r["answer"],
                    "default": not by_owner,
                },
                limits=get_limits(state),
                from_hub=True,
                client_msg_id=f"ask-{ask_id}",
            )
        except Exception as e:  # noqa: BLE001  the row stays: the next sweep tries again
            log.warning("answer not delivered", extra={"ask": ask_id, "err": type(e).__name__})
            return False
        await messages.notify_committed(state, db, sent, OWNER if by_owner else "system")
        mid = sent["id"]
    async with db.write() as c:
        await c.execute(
            "UPDATE owner_asks SET reply_message_id=? WHERE id=? AND reply_message_id IS NULL",
            (mid, ask_id),
        )
    return mid != UNDELIVERABLE


async def sweep(db: Database, state: Any, now: datetime | None = None) -> int:
    """Apply defaults that are due, then send whatever has not reached its asker. A paused hub does neither."""
    if await Limits.is_paused(db):
        return 0
    now = now or datetime.now(UTC)
    # asked before the write (the guard writes too). A jumped clock makes every default "due", which would answer for him;
    # what he has answered himself still goes out below
    if not await clockguard.holds():
        async with db.write() as c:
            await c.execute(
                "UPDATE owner_asks SET answer=default_option, answered_by='default', answered_at=?"
                " WHERE answered_at IS NULL AND deadline <= ?",
                (_iso(now), _iso(now)),
            )
    rows = await db.fetchall(
        "SELECT id FROM owner_asks WHERE answered_at IS NOT NULL AND reply_message_id IS NULL ORDER BY answered_at LIMIT 50"
    )
    return sum([await deliver(db, state, r["id"]) for r in rows])


async def loop(db: Database, state: Any) -> None:
    while True:
        try:
            await sweep(db, state)
            alive.beat()
        except Exception:  # noqa: BLE001  the next pass tries again
            log.exception("ask_owner sweep failed")
        await asyncio.sleep(SWEEP_S)
