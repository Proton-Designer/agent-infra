"""Item 41: a task the model refused (docs/runbooks/refusal-route.md). Off unless HUB_REFUSAL_ROUTE.

`told`      the host says that a turn of a member ended as a refusal: one line here (agent, card, model, kind, time; never a word of the
            conversation), and the card waits for its team's lead. A second refusal adds to that same wait and sends nothing.
`give`      "Give it to another model": only by a press of Ayman, whatever the model; no lead, no other agent and not the hub. The
            card's title and details go to hub.teams.other_model, its answer comes back as a file on the card, for the lead to check.
            The card keeps waiting: whether the answer is any good is a person's or the lead's word.
`on_card`   what the console's card shows.

Nothing here calls `give`: without a press nothing happens. Only a kind on the list MAY_BE_GIVEN can be given on at all; any other kind, one
that was not said and one of tomorrow is given on by nobody."""

from __future__ import annotations

import asyncio
import io
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from starlette.datastructures import Headers, UploadFile

from hub.auth.deps import AuthContext
from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import new_id, now
from hub.limits import Limits, get_limits
from hub.messages import attachments as atts
from hub.messages.envelope import OWNER_ID
from hub.rooms.errors import HubError
from hub.teams import blockers, other_model
from hub.teams import common as cm
from hub_teams.refusals import KINDS, MODEL, TOLD

log = logging.getLogger("hub.refusals")

LATE = timedelta(hours=1)  # an older one stops no card any more: it is only a line on it
OLDEST = timedelta(days=1)
AHEAD = timedelta(minutes=2)  # the clocks of two machines
REFUSED = "the model refused this task"  # how the hub's own block begins
FILE = "answer by another model, not checked.md"
KIND_WORDS = {
    "cyber": "computer security",
    "cryptanalysis": "breaking encryption",
    "bio": "biology",
    "frontier_llm": "building large AI models",
    "reasoning_extraction": "writing out its own reasoning; wording the task differently usually helps",
    "general_harms": "harmful content",
    "other": "a kind this hub does not know yet",
    "not_said": "the kind was not said",
}
# The kinds that may be given to another model. A list of what may, so that whatever is not on it may not. `cyber`: work on
# Ayman's own systems is what gets refused by mistake
MAY_BE_GIVEN = frozenset({"cyber"})
NOT_GIVEN = "The model refused this. It is not given on: change the task or drop it."
ANSWER_S = 60.0  # how long another model may take
LOST_S = (
    ANSWER_S + 60
)  # asked longer ago than this and no answer: there will be none (the hub restarted in the middle)


def on(state: Any) -> bool:
    return bool(getattr(getattr(state, "settings", None), "refusal_route", False))


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _given_on(lines: list[Any]) -> bool:
    """May a card with these refusals be given to another model at all? Every single one of them has to be of a kind that may."""
    return bool(lines) and all(f["kind"] in MAY_BE_GIVEN for f in lines)


def _fact(given: Any, at_now: datetime) -> tuple[str, str, str] | None:
    """(at, model, kind) of one told refusal, each in a fixed form, else None: nothing else of what was sent is kept."""
    if not isinstance(given, dict):
        return None
    try:
        at = datetime.fromisoformat(str(given.get("at")).replace("Z", "+00:00"))
        if at.tzinfo is None or not at_now - OLDEST <= at <= at_now + AHEAD:
            return None
    except ValueError:
        return None
    model, kind = given.get("model"), given.get("kind")
    return (
        _iso(at),
        model if isinstance(model, str) and MODEL.fullmatch(model) else "unknown",
        kind if isinstance(kind, str) and kind in (*KINDS, "not_said") else "other",
    )


async def told(db: Database, state: Any, team: Any, agent_id: str, given: Any) -> None:
    """From the host's report. Told again with every report, so each step is done once and what failed is tried again. Never raises:
    a report is about more than this."""
    if not on(state) or not isinstance(given, list):
        return
    at_now = datetime.now(UTC)
    for one in given[-TOLD:]:
        fact = _fact(one, at_now)
        if fact is None:
            continue
        # a later turn went well, or it is long ago: then no card is stopped for it
        over = one.get("over") is True or fact[0] < _iso(at_now - LATE)
        try:
            known = await db.fetchone(
                "SELECT settled FROM refusals WHERE agent_id=? AND at=?", (agent_id, fact[0])
            )
            if known is None:
                await _keep(db, team, agent_id, *fact)
            if known is None or not known["settled"]:
                await _block(db, state, team, agent_id, fact[0], over)
        except Exception:  # noqa: BLE001  the next report tries again
            log.exception("refusal not passed on", extra={"agent": agent_id})


async def _keep(db: Database, team: Any, agent_id: str, at: str, model: str, kind: str) -> None:
    async with db.write() as c:
        # the card the team page shows as its work: the newest in progress; else the one that waits, for a refusal before others
        async with c.execute(
            "SELECT t.message_id FROM tasks t WHERE t.team_id=? AND t.assignee_id=? AND (t.claimed_at IS NULL OR t.claimed_at<=?)"
            " AND t.state IN ('working','input_required') ORDER BY t.state='working' DESC,"
            " EXISTS (SELECT 1 FROM refusals f JOIN task_blockers b ON b.id=f.blocker_id AND b.resolved_at IS NULL"
            " WHERE f.task_id=t.message_id) DESC, t.updated_at DESC LIMIT 1",
            (team["id"], agent_id, at),
        ) as cur:
            row = await cur.fetchone()
        card = row["message_id"] if row else None
        cur = await c.execute(
            "INSERT OR IGNORE INTO refusals(id, agent_id, team_id, task_id, model, kind, at, settled) VALUES (?,?,?,?,?,?,?,?)",
            (new_id(), agent_id, team["id"], card, model, kind, at, int(card is None)),
        )
        if cur.rowcount == 1:
            detail = {"agent": agent_id, "model": model, "kind": kind, "at": at}
            await audit(c, "system", "task.refused", card or team["id"], detail)


async def _block(db: Database, state: Any, team: Any, agent_id: str, at: str, over: bool) -> None:
    f = await db.fetchone(
        "SELECT * FROM refusals WHERE agent_id=? AND at=? AND settled=0", (agent_id, at)
    )
    if f is None or await Limits.is_paused(db):
        return
    from hub.teams import pipeline  # lazy: it reads the cards this module writes about

    card = f["task_id"]
    wait = await _wait(db, card)
    if wait is None and not over:
        t = await db.fetchone("SELECT state, assignee_id FROM tasks WHERE message_id=?", (card,))
        other = await db.fetchone(
            "SELECT 1 FROM task_blockers WHERE task_id=? AND resolved_at IS NULL", (card,)
        )
        if t is not None and t["state"] == "working" and other is None and team["lead_agent_id"]:
            await pipeline.block_task(
                db, state, blockers.HUB, card, "agent", team["lead_agent_id"],
                _reason([f], await _lines(db, card)),
            )  # fmt: skip
            wait = await _wait(db, card)
    async with db.write() as c:
        bid = wait["id"] if wait else None
        cur = await c.execute(
            "UPDATE refusals SET settled=1, blocker_id=? WHERE id=? AND settled=0 AND (? IS NULL OR EXISTS"
            " (SELECT 1 FROM task_blockers WHERE id=? AND resolved_at IS NULL))",
            (bid, f["id"], bid, bid),
        )
        if cur.rowcount != 1:
            return  # that wait ended a moment ago: the next report looks again
        if wait is None:
            return  # it waits for something else, nobody works on it, or the work went on: the line on the card is enough
        async with c.execute(
            "SELECT * FROM refusals WHERE blocker_id=? ORDER BY at", (wait["id"],)
        ) as cur:
            all_ = list(await cur.fetchall())
        async with c.execute("SELECT * FROM refusals WHERE task_id=?", (card,)) as cur:
            lines = list(await cur.fetchall())
        if len(all_) > 1:
            await c.execute(
                "UPDATE task_blockers SET reason=? WHERE id=? AND resolved_at IS NULL",
                (_reason(all_, lines), wait["id"]),
            )


def _reason(all_: list[Any], lines: list[Any]) -> str:
    """The hub's words only. `all_`: the refusals of this wait; `lines`: all that the card ever had."""
    last = all_[-1]
    times = f", {len(all_)} times now" if len(all_) > 1 else ""
    said = f"{REFUSED}{times} ({last['model']}: {KIND_WORDS[last['kind']]})"
    if not _given_on(lines):
        return f"{said}. It is not given on: change the task or drop it"
    return f"{said}. Change the task, split it or drop it; or Ayman can give it to another model with the button on the card"


async def _wait(db: Database, card: str) -> Any:
    """The card's open wait, when it is there because of a refusal (also after the turn passed on from a lead that is gone)."""
    return await db.fetchone(
        "SELECT b.id, t.assignee_id FROM task_blockers b JOIN tasks t ON t.message_id=b.task_id WHERE b.task_id=? AND b.resolved_at IS NULL"
        " AND b.created_by='system' AND instr(b.reason, ?)>0 AND EXISTS (SELECT 1 FROM refusals f WHERE f.task_id=b.task_id)",
        (card, REFUSED),
    )


async def _lines(db: Database, card: str) -> list[Any]:
    return await db.fetchall("SELECT * FROM refusals WHERE task_id=? ORDER BY at", (card,))


def may_press(ctx: AuthContext) -> bool:
    """Ayman, and nobody else: no lead, no other agent, not the hub, and no other identity of the owner's tier."""
    return ctx.agent_id == OWNER_ID and cm.is_owner(ctx)


async def give(db: Database, state: Any, ctx: AuthContext, task_id: str) -> dict[str, Any]:
    """The press. Only the console's route calls this (his session and the form check); /v1 and hub-card have no way to it."""
    from hub.teams import pipeline

    if not on(state):
        raise HubError(404, "giving a refused card to another model is switched off")
    r, team = await pipeline._load(db, ctx, task_id)  # noqa: SLF001
    if not may_press(ctx):
        raise HubError(403, "only Ayman gives a card to another model: the button on the card")
    await get_limits(state).guard_paused(db, ctx)
    wait = await _wait(db, task_id)
    if wait is None:
        raise HubError(409, "this card is not waiting because of a refusal")
    if not _given_on(await _lines(db, task_id)):
        raise HubError(409, NOT_GIVEN)
    model = other_model.chosen()
    pressed = now()
    async with db.write() as c:
        # looked at again where it is given: another refusal may have been told since
        async with c.execute("SELECT kind FROM refusals WHERE task_id=?", (task_id,)) as cur:
            if not _given_on(list(await cur.fetchall())):
                raise HubError(409, NOT_GIVEN)
        cur = await c.execute(
            "INSERT INTO other_model_answers(blocker_id, task_id, pressed_by, pressed_at, model) VALUES (?,?,?,?,?)"
            " ON CONFLICT(blocker_id) DO UPDATE SET pressed_by=excluded.pressed_by, pressed_at=excluded.pressed_at,"
            " model=excluded.model, state='asked' WHERE state='failed' OR (state='asked' AND other_model_answers.pressed_at<?)",
            (wait["id"], task_id, ctx.agent_id, pressed, model.name, _lost_before()),
        )
        if cur.rowcount != 1:
            raise HubError(409, "it was given to another model already")
        sent = {"model": model.name, "sends_to": model.sends_to}
        await audit(c, ctx.agent_id, "task.other_model", task_id, sent)
    card = pipeline._task_json(r)  # noqa: SLF001
    try:
        got = await asyncio.wait_for(
            model.answer(other_model.Card(card["title"], card["details"])), ANSWER_S
        )
        file = await _hang(db, state, task_id, wait["id"], pressed, model.name, got.text)
    except Exception as e:
        log.exception("no answer from the other model", extra={"task": task_id})
        async with db.write() as c:
            await c.execute(
                "UPDATE other_model_answers SET state='failed' WHERE blocker_id=? AND state='asked' AND pressed_at=?",
                (wait["id"], pressed),
            )
            await audit(c, "system", "task.other_model", task_id, {"failed": True}, ok=False)
        raise HubError(502, "the other model gave no answer; you can press again") from e
    lead = team["lead_agent_id"]
    if lead:
        await pipeline._dm(  # noqa: SLF001
            db, state, blockers.HUB, lead,
            f"Another model answered the refused card '{card['title']}'. Nobody has checked the answer: read the file {file['id']}"
            f" on the card, then say how the card goes on (task {task_id})",
            {"kind": "other_model_answer", "task_id": task_id, "team_id": team["id"]},
        )  # fmt: skip
    return {"id": task_id, "file": file, "by": model.name, "checked": False}


def _lost_before() -> str:
    return _iso(datetime.now(UTC) - timedelta(seconds=LOST_S))


async def _hang(
    db: Database, state: Any, task_id: str, wait: str, pressed: str, model: str, text: str
) -> dict[str, Any]:
    """The answer as a file on the card, marked as not checked in its name and in its first line."""
    room = await db.fetchone("SELECT room_id AS id FROM messages WHERE id=?", (task_id,))
    assert room is not None  # the card was read from it
    marked = f"> By another model ({model}), not checked.\n\n{text}".encode()
    up = UploadFile(io.BytesIO(marked), filename=FILE, headers=Headers({"content-type": "text/markdown"}))  # fmt: skip
    file = await atts.save_upload(db, state.settings, blockers.HUB, room, up)
    try:
        async with db.write() as c:
            await atts.claim(c, blockers.HUB, room["id"], task_id, [file["id"]])
            cur = await c.execute(
                "UPDATE other_model_answers SET state='answered', attachment_id=?, answered_at=?"
                " WHERE blocker_id=? AND state='asked' AND pressed_at=?",
                (file["id"], now(), wait, pressed),
            )
            if cur.rowcount != 1:
                raise HubError(409, "it was given on once more meanwhile: this answer is too late")
            await audit(c, "system", "task.other_model", task_id, {"file": file["id"]})
    except BaseException:
        await atts.drop_unsent(db, state.settings, blockers.HUB, [file["id"]])
        raise
    return file


async def on_card(
    db: Database, state: Any, ctx: AuthContext, task_id: str
) -> dict[str, Any] | None:
    """For the console's card: what was refused, the button if this reader may press it, and what came back."""
    if not on(state) or not (lines := await _lines(db, task_id)):
        return None
    wait = await _wait(db, task_id)
    lost = _lost_before()
    answers = [
        dict(a) | ({"state": "failed"} if a["state"] == "asked" and a["pressed_at"] < lost else {})
        for a in await db.fetchall(
            "SELECT x.*, a.name, a.size FROM other_model_answers x LEFT JOIN attachments a ON a.id=x.attachment_id"
            " WHERE x.task_id=? ORDER BY x.pressed_at",
            (task_id,),
        )
    ]
    given = wait is not None and any(
        a["blocker_id"] == wait["id"] and a["state"] != "failed" for a in answers
    )
    return {
        "lines": [
            {"at": f["at"], "agent": f["agent_id"], "model": f["model"], "kind": KIND_WORDS[f["kind"]]}
            for f in lines
        ],
        "not_given": "" if _given_on(lines) else NOT_GIVEN,
        "button": wait is not None and _given_on(lines) and not given and may_press(ctx),
        "where": other_model.where(other_model.chosen()),
        "answers": answers,
    }  # fmt: skip
