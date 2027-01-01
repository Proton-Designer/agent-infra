"""Questions, reports and acceptance on directives (TASK-210, part B).

A holder (identity from the token) asks everything that blocks it in one batch, and later reports each acceptance item with its
evidence. Only the directive's creator or Ayman answers, accepts or sends back; `done` comes from that acceptance.

Messages are typed (`data.kind`: ask | answer | report | decision). An answer or decision travels as Ayman's own message only when
Ayman himself, authenticated, wrote it, and it never quotes the agent's text: nothing an agent wrote comes back in his voice."""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from hub.auth.deps import AuthContext
from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import new_id
from hub.db.util import now as now_iso
from hub.limits import Limits, get_limits
from hub.messages import attention
from hub.rooms.errors import HubError
from hub.teams import common as cm
from hub.teams import delivery

log = logging.getLogger("hub.teams.reports")

MAX_QUESTIONS = 10
MAX_ITEMS = 20
OVERDUE_ESCALATE_S = 3600  # after the one reminder: Ayman's list


def _text(value: Any, name: str, limit: int, required: bool = True) -> str:
    text = value.strip() if isinstance(value, str) else ""
    if (required and not text) or len(text) > limit:
        raise HubError(422, f"{name} must be {1 if required else 0}-{limit} characters")
    return text


async def _holding(db: Database, ctx: AuthContext, goal_id: str, version: int) -> Any:
    row = (await delivery.latest(db, goal_id)).get(ctx.agent_id)
    if row is None or row["role"] != "holder" or row["event"] not in ("new", "changed"):
        raise HubError(404, "no such directive for you")
    goal = await db.fetchone("SELECT * FROM goals WHERE id=?", (goal_id,))
    if goal is None or goal["status"] != "active" or goal["archived_at"]:
        raise HubError(409, "the directive is not active")
    if version != row["version"]:
        raise HubError(
            409, f"the directive changed: read it again, it is at version {row['version']}"
        )
    return goal


def may_decide(ctx: AuthContext, goal: Any) -> bool:
    """The creator, or Ayman. Not a director, not an admin agent, and a holder only if it created the directive itself."""
    is_ayman = ctx.agent_id == delivery.OWNER and ctx.tier == "owner"
    return is_ayman or ctx.agent_id == (goal["created_by"] or goal["owner_id"])


async def _goal_for_decider(db: Database, ctx: AuthContext, goal_id: str) -> Any:
    goal = await db.fetchone("SELECT * FROM goals WHERE id=?", (goal_id,))
    if goal is None or not may_decide(ctx, goal):
        raise HubError(403, "only the directive's creator or Ayman may do this")
    return goal


async def _emit(db: Database, state: Any, goal: Any) -> None:
    await cm.emit(
        state,
        db,
        "directive.updated",
        {"directive_id": goal["id"], "team_id": goal["team_id"]},
        goal["team_id"],
    )


async def _dm(
    db: Database, state: Any, sender: AuthContext, to: str, body: str, data: dict[str, Any], *, cls: str = "",
    key: str | None = None,
) -> str | None:  # fmt: skip
    """None = not sent (hub paused, or the send failed): the caller leaves the mark empty and the sweep tries again.
    `cls`: this message blocks on its reader; if that is Ayman it still rings him (TASK-244). `key`: sent once under it, however
    many passes send it."""
    from hub.messages import service as messages

    if await Limits.is_paused(db):
        return None
    try:
        wants = (
            (cls, f"{data.get('kind')}:{sender.agent_id}:{data.get('directive_id')}")
            if cls
            else None
        )
        out = await messages.send_dm(
            db, sender, to, body, data=data, limits=get_limits(state), from_hub=True,
            owner_attention=wants if to == delivery.OWNER else None, client_msg_id=key,
        )  # fmt: skip
        await messages.notify_committed(state, db, out, sender.agent_id)
        return out["id"]
    except Exception as e:  # noqa: BLE001
        log.warning("directive message failed", extra={"to": to, "err": type(e).__name__})
        return None


async def ask(
    db: Database, state: Any, ctx: AuthContext, goal_id: str, version: int, questions: list[str], assumptions: str = ""
) -> dict[str, Any]:  # fmt: skip
    goal = await _holding(db, ctx, goal_id, version)
    if not isinstance(questions, list) or not 1 <= len(questions) <= MAX_QUESTIONS:
        raise HubError(422, f"questions: 1-{MAX_QUESTIONS}, everything that blocks you in one call")
    asked = [_text(q, "each question", 500) for q in questions]
    assumed = _text(assumptions, "assumptions", 2000, required=False)
    qid = new_id()
    async with db.write() as c:
        if await db.fetchone(
            "SELECT 1 FROM goal_questions WHERE goal_id=? AND asked_by=? AND answered_at IS NULL",
            (goal_id, ctx.agent_id),
        ):
            raise HubError(409, "your earlier questions on it are not answered yet")
        await c.execute(
            "INSERT INTO goal_questions(id, goal_id, version, asked_by, questions, assumptions, asked_at) VALUES (?,?,?,?,?,?,?)",
            (qid, goal_id, version, ctx.agent_id, json.dumps(asked), assumed or None, now_iso()),
        )
        await audit(
            c, ctx.agent_id, "directive.ask", goal_id, {"question": qid, "count": len(asked)}
        )
    creator = goal["created_by"] or goal["owner_id"]
    if creator != ctx.agent_id:
        body = "\n".join(
            [f"Questions on directive {goal_id} (question {qid}):", *(f"- {q}" for q in asked)]
        )
        if assumed:
            body += f"\nMeanwhile I assume: {assumed}"
        await _dm(
            db,
            state,
            ctx,
            creator,
            body,
            {"kind": "ask", "directive_id": goal_id, "question_id": qid},
            cls=attention.QUESTION,
        )
    await _emit(db, state, goal)
    return {
        "ok": True,
        "question_id": qid,
        "next": "carry on with whatever the questions do not block",
    }


async def answer(
    db: Database, state: Any, ctx: AuthContext, goal_id: str, question_id: str, text: str
) -> dict[str, Any]:
    goal = await _goal_for_decider(db, ctx, goal_id)
    said = _text(text, "answer", 4000)
    async with db.write() as c:
        q = await db.fetchone(
            "SELECT * FROM goal_questions WHERE id=? AND goal_id=?", (question_id, goal_id)
        )
        if q is None:
            raise HubError(404, "no such question")
        if q["answered_at"]:
            raise HubError(409, "already answered")
        await c.execute(
            "UPDATE goal_questions SET answer=?, answered_by=?, answered_at=? WHERE id=?",
            (said, ctx.agent_id, now_iso(), question_id),
        )
        await audit(c, ctx.agent_id, "directive.answer", goal_id, {"question": question_id})
    await send_pending(db, state)
    await _emit(db, state, goal)
    return {"ok": True, "question_id": question_id}


async def report(
    db: Database, state: Any, ctx: AuthContext, goal_id: str, version: int, items: list[dict[str, Any]], summary: str
) -> dict[str, Any]:  # fmt: skip
    goal = await _holding(db, ctx, goal_id, version)
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_ITEMS:
        raise HubError(422, f"items: 1-{MAX_ITEMS} of {{criterion, met, evidence}}")
    clean = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("met"), bool):
            raise HubError(422, "each item is {criterion, met: true|false, evidence}")
        clean.append({
            "criterion": _text(item.get("criterion"), "criterion", 300),
            "met": item["met"],
            # "met" without evidence is only a claim
            "evidence": _text(item.get("evidence"), "evidence (required for a met item)", 1000, required=item["met"]),
        })  # fmt: skip
    said = _text(summary, "summary", 2000)
    rid = new_id()
    async with db.write() as c:
        await c.execute(
            "UPDATE goal_reports SET decision='replaced', decided_at=? WHERE goal_id=? AND reporter=? AND decision IS NULL",
            (now_iso(), goal_id, ctx.agent_id),
        )
        await c.execute(
            "INSERT INTO goal_reports(id, goal_id, version, reporter, items, summary, at) VALUES (?,?,?,?,?,?,?)",
            (rid, goal_id, version, ctx.agent_id, json.dumps(clean), said, now_iso()),
        )
        await audit(
            c,
            ctx.agent_id,
            "directive.report",
            goal_id,
            {"report": rid, "met": sum(i["met"] for i in clean), "of": len(clean)},
        )
    creator = goal["created_by"] or goal["owner_id"]
    if creator != ctx.agent_id:
        await _dm(
            db, state, ctx, creator,
            f"Report on directive {goal_id} (report {rid}): {sum(i['met'] for i in clean)} of {len(clean)} items met. get_directive for the evidence.",
            {"kind": "report", "directive_id": goal_id, "report_id": rid},
            cls=attention.DECISION,  # it waits for him to accept or send back
        )  # fmt: skip
    await _emit(db, state, goal)
    return {"ok": True, "report_id": rid, "next": "the creator or Ayman accepts or sends it back"}


async def decide(
    db: Database,
    state: Any,
    ctx: AuthContext,
    goal_id: str,
    report_id: str,
    accept: bool,
    note: str = "",
) -> dict[str, Any]:
    goal = await _goal_for_decider(db, ctx, goal_id)
    why = _text(note, "note", 2000, required=not accept)
    async with db.write() as c:
        r = await db.fetchone(
            "SELECT * FROM goal_reports WHERE id=? AND goal_id=?", (report_id, goal_id)
        )
        if r is None:
            raise HubError(404, "no such report")
        now_goal = await db.fetchone("SELECT version, status FROM goals WHERE id=?", (goal_id,))
        assert now_goal is not None  # read under the same lock as the report that references it
        if r["decision"]:
            raise HubError(409, "that report was already decided or replaced")
        if accept and r["version"] != now_goal["version"]:
            raise HubError(409, "the directive changed after this report: send it back")
        await c.execute(
            "UPDATE goal_reports SET decision=?, decided_by=?, decided_at=?, note=? WHERE id=?",
            (
                "accepted" if accept else "sent_back",
                ctx.agent_id,
                now_iso(),
                why or None,
                report_id,
            ),
        )
        if accept and now_goal["status"] != "done":
            await c.execute(
                "UPDATE goals SET status='done', updated_at=? WHERE id=?", (now_iso(), goal_id)
            )
            await c.execute(
                "UPDATE goal_deliveries SET superseded=1 WHERE goal_id=? AND message_id IS NULL",
                (goal_id,),
            )
        await audit(
            c,
            ctx.agent_id,
            "directive.accept" if accept else "directive.send_back",
            goal_id,
            {"report": report_id},
        )
    await send_pending(db, state)
    await _emit(db, state, goal)
    return {"ok": True, "report_id": report_id, "decision": "accepted" if accept else "sent_back"}


async def _voice(db: Database, agent_id: str) -> AuthContext:
    """The sender of an answer or decision: whoever gave it, with its own kind and tier and no more than the right to send.
    `ayman` is stored only for Ayman's own authenticated action (may_decide)."""
    if agent_id == delivery.OWNER:
        return delivery._ctx_for(delivery.OWNER)
    a = await db.fetchone("SELECT kind, trust_tier FROM agents WHERE id=?", (agent_id,))
    return AuthContext(
        agent_id, a["kind"] if a else "sdk_worker", a["trust_tier"] if a else "local", "permanent", None,
        frozenset({"hub:send", "hub:read"}), "directive",
    )  # fmt: skip


async def send_pending(db: Database, state: Any) -> None:
    async with delivery._lock:
        for q in await db.fetchall(
            "SELECT * FROM goal_questions WHERE answered_at IS NOT NULL AND answer_message_id IS NULL LIMIT 50"
        ):
            mid = await _dm(
                db, state, await _voice(db, q["answered_by"]), q["asked_by"],
                f"Answer to your question on directive {q['goal_id']} (question {q['id']}):\n{q['answer']}",
                {"kind": "answer", "directive_id": q["goal_id"], "question_id": q["id"]},
            )  # fmt: skip
            if mid:
                async with db.write() as c:
                    await c.execute(
                        "UPDATE goal_questions SET answer_message_id=? WHERE id=?", (mid, q["id"])
                    )
        for r in await db.fetchall(
            "SELECT * FROM goal_reports WHERE decision IN ('accepted','sent_back') AND decision_message_id IS NULL AND decided_by != reporter LIMIT 50"
        ):
            word = (
                "was ACCEPTED: the directive is done." if r["decision"] == "accepted"
                else f"was SENT BACK. What is missing:\n{r['note']}"
            )  # fmt: skip
            # an accept is the hub's sentence; a send back quotes what is missing in the decider's words
            by = r["decided_by"]
            hubs = r["decision"] == "accepted" and by == delivery.OWNER
            mid = await _dm(
                db, state, delivery._ctx_for("system") if hubs else await _voice(db, by), r["reporter"],
                f"Your report on directive {r['goal_id']} {word}",
                {"kind": "decision", "directive_id": r["goal_id"], "report_id": r["id"], "decision": r["decision"]},
            )  # fmt: skip
            if mid:
                async with db.write() as c:
                    await c.execute(
                        "UPDATE goal_reports SET decision_message_id=? WHERE id=?", (mid, r["id"])
                    )


async def remind_overdue(db: Database, state: Any, at: datetime) -> None:
    """One reminder to the holders of an active directive past its due time. Sent under a key first and marked after: two passes at
    the same moment say it once, and a hub that stops between says it again to nobody and leaves nobody out."""
    stamp = at.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    for g in await db.fetchall(
        "SELECT id, due_at FROM goals WHERE authors IS NOT NULL AND status='active' AND archived_at IS NULL AND due_at IS NOT NULL"
        " AND overdue_reminded_at IS NULL AND julianday(due_at) < julianday(?)",
        (stamp,),
    ):
        hold, _ = await delivery.holders(db, g["id"])
        sent = [
            await _dm(
                db,
                state,
                delivery._ctx_for("system"),
                agent,
                f"Directive {g['id']} is past its due time. report_directive with where it stands, or ask_directive what blocks it.",
                {"kind": "directive_overdue", "directive_id": g["id"]},
                key="overdue:"
                + hashlib.sha256(f"{g['id']}|{g['due_at']}|{agent}".encode()).hexdigest()[:32],
            )  # fmt: skip
            for agent in hold
        ]
        if hold and all(sent):
            async with db.write() as c:
                await c.execute(  # not a date that was set since: that is a new promise
                    "UPDATE goals SET overdue_reminded_at=? WHERE id=? AND due_at=?",
                    (stamp, g["id"], g["due_at"]),
                )


async def of_goal(db: Database, goal_id: str) -> dict[str, Any]:
    questions = await db.fetchall(
        "SELECT * FROM goal_questions WHERE goal_id=? ORDER BY asked_at DESC LIMIT 20", (goal_id,)
    )
    found = await db.fetchall(
        "SELECT * FROM goal_reports WHERE goal_id=? ORDER BY at DESC LIMIT 10", (goal_id,)
    )
    return {
        "questions": [
            {
                k: q[k]
                for k in (
                    "id",
                    "version",
                    "asked_by",
                    "assumptions",
                    "asked_at",
                    "answer",
                    "answered_by",
                    "answered_at",
                )
            }
            | {"questions": cm.loads(q["questions"], [])}
            for q in questions
        ],
        "reports": [
            {
                k: r[k]
                for k in (
                    "id",
                    "version",
                    "reporter",
                    "summary",
                    "at",
                    "decision",
                    "decided_by",
                    "decided_at",
                    "note",
                )
            }
            | {"items": cm.loads(r["items"], [])}
            for r in found
        ],
    }


async def waiting_on_ayman(db: Database, at: datetime | None = None) -> list[dict[str, Any]]:
    """For Needs-you: unanswered questions, undecided reports, and overdue directives an hour after their reminder."""
    live = "g.status='active' AND g.archived_at IS NULL"
    out = []
    for table, cond, why in (
        ("goal_questions", "x.answered_at IS NULL", "has a question waiting for an answer"),
        ("goal_reports", "x.decision IS NULL", "has a report waiting for acceptance"),
    ):
        for g in await db.fetchall(
            f"SELECT DISTINCT g.id, g.title FROM {table} x JOIN goals g ON g.id=x.goal_id WHERE {cond} AND {live}"  # noqa: S608 - fixed text
        ):
            out.append({"directive_id": g["id"], "title": g["title"], "why": why})
    before = (
        ((at or datetime.now(UTC)) - timedelta(seconds=OVERDUE_ESCALATE_S))
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )
    for g in await db.fetchall(
        f"SELECT g.id, g.title FROM goals g WHERE {live} AND g.overdue_reminded_at IS NOT NULL AND g.overdue_reminded_at < ?",  # noqa: S608
        (before,),
    ):
        out.append({"directive_id": g["id"], "title": g["title"], "why": "is past its due time"})
    return out
