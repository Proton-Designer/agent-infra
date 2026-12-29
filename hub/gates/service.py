"""EVIDENCE-GATES P1: gate modes (off | observe | enforce), per gate and per agent, and what happened.

A gate's own code decides whether its condition is met; only when it is NOT does it call `check`. The mode then says what
follows: off nothing, observe a "would have blocked" record, enforce a refusal. Two escapes keep a wrong gate from trapping
an agent: after two refusals of one gate in one session the next attempt passes (recorded), and after three failed rounds on
one task the owner is told. Every gate starts in observe. Off altogether unless HUB_EVIDENCE_GATES=1."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import new_id, now
from hub.messages import attention, system_posts

ON = False
MODES = ("off", "observe", "enforce")
DEFAULT_MODE = "observe"
BLOCKS_BEFORE_ESCAPE = 2
ROUNDS_BEFORE_OWNER = 3
MAX_REASON = 300
KEEP_DAYS = 90
# what each gate checks; the phases that follow call `check` with these keys
GATES = {
    "proof_done": "A task moves to Done only with evidence (merged, deployed, or its check passing)",
    "claims": "A final message's claims (tests pass, committed, deployed) match the evidence",
    "directive_fields": "A directive says when it is done, what it may touch and what to return",
    "admissions": "A final message does not admit skipping, mocking or disabling a check",
    "review_rerun": "A review names the commands the reviewer re-ran, with their results",
    # PIPELINE-TRUTH F (also need HUB_PIPELINE_TRUTH)
    "card_commit": "A commit on a branch can be tied to a card",
    "card_merge": "A merge to main carries a card that is in review with APPROVE",
    "card_deploy": "A deploy carries no commit that no card names",
}


def configure(on: bool) -> None:
    global ON
    ON = on


@dataclass(frozen=True)
class Verdict:
    blocked: bool
    mode: str
    message: str = ""
    event: str = ""  # its row in gate_events, where one was written


class GateError(ValueError):
    pass


def _known(gate: str) -> None:
    if gate not in GATES:
        raise GateError(f"no such gate: {gate} (one of {', '.join(GATES)})")


async def set_mode(db: Database, actor: str, gate: str, mode: str, agent_id: str = "") -> None:
    """`mode` 'inherit' removes the row: an agent then follows everyone, everyone follows the default."""
    _known(gate)
    if mode != "inherit" and mode not in MODES:
        raise GateError(f"mode is one of {', '.join(MODES)}, inherit")
    if agent_id and await db.fetchone("SELECT 1 FROM agents WHERE id=?", (agent_id,)) is None:
        raise GateError(f"no such agent: {agent_id}")
    async with db.write() as c:
        if mode == "inherit":
            await c.execute("DELETE FROM gate_modes WHERE gate=? AND agent_id=?", (gate, agent_id))
        else:
            await c.execute(
                "INSERT INTO gate_modes(gate, agent_id, mode, updated_by, updated_at) VALUES (?,?,?,?,?)"
                " ON CONFLICT(gate, agent_id) DO UPDATE SET mode=excluded.mode, updated_by=excluded.updated_by,"
                " updated_at=excluded.updated_at",
                (gate, agent_id, mode, actor, now()),
            )
        await audit(c, actor, "gate.mode", gate, {"agent": agent_id or "everyone", "mode": mode})


async def mode_of(db: Database, gate: str, agent_id: str) -> str:
    """The agent's own row, else everyone's, else observe."""
    row = await db.fetchone(
        "SELECT mode FROM gate_modes WHERE gate=? AND agent_id IN (?, '') ORDER BY agent_id='' LIMIT 1",
        (gate, agent_id),
    )
    return row["mode"] if row else DEFAULT_MODE


async def check(
    db: Database,
    notifier: Any,
    gate: str,
    agent_id: str,
    reason: str,
    *,
    session: str = "",
    task_id: str | None = None,
    at: datetime | None = None,
) -> Verdict:
    """The gate's condition failed for `agent_id`: record it and say whether to refuse. `reason` is the gate code's own words
    (never a message body or a command with its arguments)."""
    _known(gate)
    if not ON:
        return Verdict(False, "off")
    mode = await mode_of(db, gate, agent_id)
    if mode == "off":
        return Verdict(False, mode)
    stamp = (at or datetime.now(UTC)).astimezone(UTC).isoformat(timespec="milliseconds")
    stamp = stamp.replace("+00:00", "Z")
    scope = session[:100] or task_id or stamp[:10]
    reason = " ".join(reason.split())[:MAX_REASON]
    async with db.write() as c:
        outcome = "would_block"
        if mode == "enforce":
            # refusals since the last time one was let through, of this task: an escape passes ONE attempt, not the session
            async with c.execute(
                "SELECT COUNT(*) AS n FROM gate_events WHERE gate=:g AND agent_id=:a AND scope=:s AND task_id IS :t"
                " AND outcome='blocked' AND rowid > COALESCE((SELECT MAX(rowid) FROM gate_events WHERE gate=:g AND agent_id=:a"
                " AND scope=:s AND task_id IS :t AND outcome='escaped'), 0)",
                {"g": gate, "a": agent_id, "s": scope, "t": task_id},
            ) as cur:
                row = await cur.fetchone()
            assert row is not None
            outcome = "escaped" if row["n"] >= BLOCKS_BEFORE_ESCAPE else "blocked"
        event = new_id()
        await c.execute(
            "INSERT INTO gate_events(id, at, gate, agent_id, scope, task_id, outcome, reason) VALUES (?,?,?,?,?,?,?,?)",
            (event, stamp, gate, agent_id, scope, task_id, outcome, reason),
        )
        cut = (at or datetime.now(UTC)).astimezone(UTC) - timedelta(days=KEEP_DAYS)
        await c.execute(
            "DELETE FROM gate_events WHERE at < ?",
            (cut.isoformat(timespec="milliseconds").replace("+00:00", "Z"),),
        )
        rounds = 0
        if task_id and outcome != "would_block":
            async with c.execute(
                "SELECT COUNT(*) AS n FROM gate_events WHERE gate=? AND task_id=? AND outcome != 'would_block'",
                (gate, task_id),
            ) as cur:
                row = await cur.fetchone()
            assert row is not None
            rounds = row["n"]
    if rounds == ROUNDS_BEFORE_OWNER:  # once per gate and task
        await system_posts.notify_owner(
            db,
            notifier,
            f"{agent_id} has failed the '{gate}' check {rounds} times on task {task_id}: it may need you.",
            {"alert": "gate_repair", "gate": gate, "agent": agent_id, "task_id": task_id},
            cls=attention.QUESTION,
            subject=f"gate-repair:{gate}:{task_id}",
            source=agent_id,
        )
    if outcome == "blocked":
        return Verdict(True, mode, f"Blocked by the '{gate}' check: {reason}", event)
    if outcome == "escaped":
        return Verdict(
            False, mode, f"Let through after {BLOCKS_BEFORE_ESCAPE} blocks: {reason}", event
        )
    return Verdict(False, mode, f"Would be blocked by the '{gate}' check: {reason}", event)


async def counts(db: Database, since: str) -> dict[str, dict[str, int]]:
    """gate -> outcome -> how often since `since` (an ISO time)."""
    got: dict[str, dict[str, int]] = {}
    for r in await db.fetchall(
        "SELECT gate, outcome, COUNT(*) AS n FROM gate_events WHERE at >= ? GROUP BY gate, outcome ORDER BY gate, outcome",
        (since,),
    ):
        got.setdefault(r["gate"], {})[r["outcome"]] = r["n"]
    return got


def digest_line(got: dict[str, dict[str, int]]) -> str:
    words = (("would_block", "would block"), ("blocked", "blocked"), ("escaped", "let through"))
    parts = [
        f"{gate} " + ", ".join(f"{by[k]} {label}" for k, label in words if by.get(k))
        for gate, by in got.items()
    ]
    return "gates: " + "; ".join(parts) if parts else ""


async def overview(db: Database, since: str) -> list[dict[str, Any]]:
    """For the owner: each gate with its mode for everyone, the agents that differ, and today's counts."""
    modes = await db.fetchall("SELECT gate, agent_id, mode FROM gate_modes ORDER BY agent_id")
    got = await counts(db, since)
    out = []
    for key, title in GATES.items():
        mine = [r for r in modes if r["gate"] == key]
        out.append({
            "gate": key,
            "title": title,
            "mode": next((r["mode"] for r in mine if not r["agent_id"]), DEFAULT_MODE),
            "agents": [{"agent": r["agent_id"], "mode": r["mode"]} for r in mine if r["agent_id"]],
            "counts": got.get(key, {}),
        })  # fmt: skip
    return out
