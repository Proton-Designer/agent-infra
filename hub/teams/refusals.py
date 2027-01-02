"""Item 41: a task the model refused (docs/runbooks/refusal-route.md). Off unless HUB_REFUSAL_ROUTE.

`told`      the host says that a turn of a member ended as a refusal: one line here (agent, card, model, kind, time; never a word of the
            conversation), and the card waits for its team's lead. A second refusal adds to that same wait and sends nothing.
`give`      "Give it to another model": only by a press of Ayman, or of the lead of the card's team when the lead is neither the card's
            holder nor the one that was refused. The card's title and details go to hub.teams.other_model, its answer comes back as a
            file on the card, for the lead to check. The card keeps waiting: whether the answer is any good is a person's or the lead's word.
`on_card`   what the console's card shows.

Nothing here calls `give`: without a press nothing happens. A refusal for harmful content is never passed on, by nobody."""

from __future__ import annotations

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

LATE = timedelta(hours=1)  # an older one is no news: the card has moved on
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
NEVER_GIVEN = frozenset({"general_harms"})


def on(state: Any) -> bool:
    return bool(getattr(getattr(state, "settings", None), "refusal_route", False))


def _fact(given: Any, at_now: datetime) -> tuple[str, str, str] | None:
    """(at, model, kind) of one told refusal, each in a fixed form, else None: nothing else of what was sent is kept."""
    if not isinstance(given, dict):
        return None
    try:
        at = datetime.fromisoformat(str(given.get("at")).replace("Z", "+00:00"))
        if at.tzinfo is None or not at_now - LATE <= at <= at_now + AHEAD:
            return None
    except ValueError:
        return None
    model, kind = given.get("model"), given.get("kind")
    return (
        at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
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
        try:
            await _keep(db, team, agent_id, *fact)
            await _block(db, state, team, agent_id, fact[0])
        except Exception:  # noqa: BLE001  the next report tries again
            log.exception("refusal not passed on", extra={"agent": agent_id})


async def _keep(db: Database, team: Any, agent_id: str, at: str, model: str, kind: str) -> None:
    async with db.write() as c:
        # the card the team page shows as its work: the newest in progress; else the one that waits because of a refusal already
        async with c.execute(
            "SELECT t.message_id FROM tasks t WHERE t.team_id=? AND t.assignee_id=? AND (t.claimed_at IS NULL OR t.claimed_at<=?)"
            " AND (t.state='working' OR (t.state='input_required' AND EXISTS (SELECT 1 FROM refusals f JOIN task_blockers b"
            " ON b.id=f.blocker_id AND b.resolved_at IS NULL WHERE f.task_id=t.message_id)))"
            " ORDER BY t.state='working' DESC, t.updated_at DESC LIMIT 1",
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


async def _block(db: Database, state: Any, team: Any, agent_id: str, at: str) -> None:
    f = await db.fetchone(
        "SELECT * FROM refusals WHERE agent_id=? AND at=? AND settled=0", (agent_id, at)
    )
    if f is None or await Limits.is_paused(db):
        return
    from hub.teams import pipeline  # lazy: it reads the cards this module writes about

    card = f["task_id"]
    wait = await _wait(db, card)
    if wait is None:
        t = await db.fetchone("SELECT state, assignee_id FROM tasks WHERE message_id=?", (card,))
        other = await db.fetchone(
            "SELECT 1 FROM task_blockers WHERE task_id=? AND resolved_at IS NULL", (card,)
        )
        if t is not None and t["state"] == "working" and other is None and team["lead_agent_id"]:
            await pipeline.block_task(
                db, state, blockers.HUB, card, "agent", team["lead_agent_id"],
                _reason([f], card, t["assignee_id"] == team["lead_agent_id"]),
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
            return  # by now it waits for something else, or nobody works on it: the line on the card is enough
        async with c.execute(
            "SELECT * FROM refusals WHERE blocker_id=? ORDER BY at", (wait["id"],)
        ) as cur:
            all_ = list(await cur.fetchall())
        if len(all_) > 1:
            await c.execute(
                "UPDATE task_blockers SET reason=? WHERE id=? AND resolved_at IS NULL",
                (_reason(all_, card, wait["assignee_id"] == team["lead_agent_id"]), wait["id"]),
            )


def _reason(all_: list[Any], card: str, leads_own: bool) -> str:
    """The hub's words only. `leads_own`: the lead holds the card, so only Ayman may press."""
    last = all_[-1]
    times = f", {len(all_)} times now" if len(all_) > 1 else ""
    said = f"{REFUSED}{times} ({last['model']}: {KIND_WORDS[last['kind']]}). Word it differently, split it or drop it"
    if any(f["kind"] in NEVER_GIVEN for f in all_):
        return f"{said}. It is not given to another model"
    if leads_own:
        return f"{said}; or Ayman can give it to another model with the button on the card"
    return f"{said}; or give it to another model: the button on the card, or for the lead: hub-card another-model {card}"


async def _wait(db: Database, card: str) -> Any:
    """The card's open wait, when it is there because of a refusal (also after the turn passed on from a lead that is gone)."""
    return await db.fetchone(
        "SELECT b.id, t.assignee_id FROM task_blockers b JOIN tasks t ON t.message_id=b.task_id WHERE b.task_id=? AND b.resolved_at IS NULL"
        " AND b.created_by='system' AND instr(b.reason, ?)>0 AND EXISTS (SELECT 1 FROM refusals f WHERE f.task_id=b.task_id)",
        (card, REFUSED),
    )


async def _lines(db: Database, card: str) -> list[Any]:
    return await db.fetchall("SELECT * FROM refusals WHERE task_id=? ORDER BY at", (card,))


async def may_press(db: Database, ctx: AuthContext, team: Any, card: Any, lines: list[Any]) -> bool:
    """Ayman; or the lead of the card's team, never for a card of its own or a refusal of its own."""
    if ctx.agent_id == OWNER_ID and cm.is_owner(ctx):
        return True
    return (
        await cm.is_lead(db, ctx, team)
        and ctx.agent_id != card["assignee_id"]
        and ctx.agent_id not in {f["agent_id"] for f in lines}
    )


async def give(db: Database, state: Any, ctx: AuthContext, task_id: str) -> dict[str, Any]:
    """The press. Only the two routes that a caller's own request reaches call this."""
    from hub.teams import pipeline

    if not on(state):
        raise HubError(404, "giving a refused card to another model is switched off")
    r, team = await pipeline._load(db, ctx, task_id)  # noqa: SLF001
    cm.need_tasks(ctx)
    lines = await _lines(db, task_id)
    if not await may_press(db, ctx, team, r, lines):
        raise HubError(
            403,
            "only Ayman, or the lead of the card's team for somebody else's card, gives it to another model",
        )
    await get_limits(state).guard_paused(db, ctx)
    wait = await _wait(db, task_id)
    if wait is None:
        raise HubError(409, "this card is not waiting because of a refusal")
    if any(f["kind"] in NEVER_GIVEN for f in lines):
        raise HubError(409, "it was refused as harmful content: that is not given to another model")
    model = other_model.chosen()
    async with db.write() as c:
        cur = await c.execute(
            "INSERT INTO other_model_answers(blocker_id, task_id, pressed_by, pressed_at, model) VALUES (?,?,?,?,?)"
            " ON CONFLICT(blocker_id) DO UPDATE SET pressed_by=excluded.pressed_by, pressed_at=excluded.pressed_at,"
            " model=excluded.model, state='asked' WHERE state='failed'",
            (wait["id"], task_id, ctx.agent_id, now(), model.name),
        )
        if cur.rowcount != 1:
            raise HubError(409, "it was given to another model already")
        await audit(c, ctx.agent_id, "task.other_model", task_id, {"model": model.name})
    card = pipeline._task_json(r)  # noqa: SLF001
    try:
        got = await model.answer(other_model.Card(card["title"], card["details"]))
        file = await _hang(db, state, task_id, wait["id"], model.name, got.text)
    except Exception as e:
        log.exception("no answer from the other model", extra={"task": task_id})
        async with db.write() as c:
            await c.execute(
                "UPDATE other_model_answers SET state='failed' WHERE blocker_id=? AND state='asked'",
                (wait["id"],),
            )
            await audit(c, "system", "task.other_model", task_id, {"failed": True}, ok=False)
        raise HubError(502, "the other model gave no answer; you can press again") from e
    lead = team["lead_agent_id"]
    if lead and lead != ctx.agent_id:
        await pipeline._dm(  # noqa: SLF001
            db, state, blockers.HUB, lead,
            f"Another model answered the refused card '{card['title']}'. Nobody has checked the answer: read the file {file['id']}"
            f" on the card, then say how the card goes on (task {task_id})",
            {"kind": "other_model_answer", "task_id": task_id, "team_id": team["id"]},
        )  # fmt: skip
    return {"id": task_id, "file": file, "by": model.name, "checked": False}


async def _hang(
    db: Database, state: Any, task_id: str, wait: str, model: str, text: str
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
            await c.execute(
                "UPDATE other_model_answers SET state='answered', attachment_id=?, answered_at=? WHERE blocker_id=?",
                (file["id"], now(), wait),
            )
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
    card = await db.fetchone(
        "SELECT team_id, assignee_id FROM tasks WHERE message_id=?", (task_id,)
    )
    team = await cm.team_row(db, card["team_id"]) if card and card["team_id"] else None
    wait = await _wait(db, task_id)
    answers = await db.fetchall(
        "SELECT x.*, a.name, a.size FROM other_model_answers x LEFT JOIN attachments a ON a.id=x.attachment_id"
        " WHERE x.task_id=? ORDER BY x.pressed_at",
        (task_id,),
    )
    never = any(f["kind"] in NEVER_GIVEN for f in lines)
    given = wait is not None and any(
        a["blocker_id"] == wait["id"] and a["state"] != "failed" for a in answers
    )
    return {
        "lines": [
            {"at": f["at"], "agent": f["agent_id"], "model": f["model"], "kind": KIND_WORDS[f["kind"]]}
            for f in lines
        ],
        "never": never,
        "button": bool(
            wait and team and not never and not given and await may_press(db, ctx, team, card, lines)
        ),
        "answers": [dict(a) for a in answers],
    }  # fmt: skip
