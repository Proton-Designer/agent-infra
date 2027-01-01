"""RM-6 step 1: who may sleep when idle, and who would right now. NOTHING sleeps: this writes a practice log.

Two halves make one answer. The member's own machine says what only it can see (a turn, typed text, a question on screen, a
running command or job, a timer, a conversation that moved within the hour), as short codes in the resources report. The hub
adds what only it knows: the setting, unread messages, open questions, a card being worked on, a directive not yet answered.
No report (machine or hub down) means no line, so nobody would sleep."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from hub.auth.audit import audit
from hub.console import timefmt
from hub.db.conn import Database
from hub.rooms.errors import HubError
from hub.teams.forgotten import FORGOTTEN_S

ALWAYS, SLEEPS = "always", "sleeps"
NOTE_S = 600  # an unchanged answer is written this often
KEEP_DAYS = 7
SHOWN_S = 300  # older than this a line says nothing about now
# what the machine's codes mean; a code not listed here still keeps the member awake, under its own name
HERE = {
    "window": "its window could not be read",
    "turn": "a turn is running",
    "compacting": "it is compacting",
    "question": "a question is on its screen",
    "typed": "something is typed in its input box",
    "screen": "its screen is blocked",
    "footer": "its screen is not a plain empty prompt",
    "command": "a command of its own is still running",
    "job": "it has a job queued or running",
    "timer": "it has a timer set",
    "talk": "its conversation moved within the hour",
    "noresume": "its conversation was not found, so it could not come back",
}


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


async def own(db: Database, kind: str, ident: str) -> str | None:
    row = await db.fetchone("SELECT mode FROM sleep_settings WHERE kind=? AND id=?", (kind, ident))
    return row["mode"] if row else None


async def mode_of(db: Database, agent_id: str) -> str:
    """The agent's own setting, else its team's ("always on" if any of its teams says so), else "sleeps when idle"."""
    row = await db.fetchone(
        "SELECT COALESCE((SELECT mode FROM sleep_settings WHERE kind='agent' AND id=:a),"
        " (SELECT s.mode FROM team_members m JOIN sleep_settings s ON s.kind='team' AND s.id=m.team_id"
        " WHERE m.agent_id=:a AND m.removed_at IS NULL ORDER BY s.mode LIMIT 1), 'sleeps') AS mode",
        {"a": agent_id},
    )
    return row["mode"] if row else SLEEPS


async def setting(db: Database, kind: str, ident: str) -> dict[str, Any] | None:
    """What the setting control shows: the row of its own, and for an agent what it goes by without one. None: no such subject."""
    table = "agents" if kind == "agent" else "teams"
    if not await db.fetchone(f"SELECT 1 FROM {table} WHERE id=?", (ident,)):  # noqa: S608 (one of two fixed names)
        return None
    out: dict[str, Any] = {"mode": await own(db, kind, ident), "team": False, "inherited": SLEEPS}
    if kind == "agent":
        row = await db.fetchone(
            "SELECT s.mode FROM team_members m LEFT JOIN sleep_settings s ON s.kind='team' AND s.id=m.team_id"
            " WHERE m.agent_id=? AND m.removed_at IS NULL ORDER BY s.mode IS NULL, s.mode LIMIT 1",
            (ident,),
        )
        out |= {"team": row is not None, "inherited": (row and row["mode"]) or SLEEPS}
    return out


async def set_mode(db: Database, kind: str, ident: str, mode: str | None, by: str) -> None:
    """`mode` None removes the row: an agent then goes by its team, a team by the default."""
    if kind not in ("agent", "team") or mode not in (ALWAYS, SLEEPS, None):
        raise ValueError("bad sleep setting")
    async with db.write() as c:
        if mode is None:
            await c.execute("DELETE FROM sleep_settings WHERE kind=? AND id=?", (kind, ident))
        else:
            await c.execute(
                "INSERT INTO sleep_settings(kind, id, mode, set_by, set_at) VALUES (?,?,?,?,?)"
                " ON CONFLICT(kind, id) DO UPDATE SET mode=excluded.mode, set_by=excluded.set_by, set_at=excluded.set_at",
                (kind, ident, mode, by, _iso(datetime.now(UTC))),
            )
        await audit(c, by, "sleep.set", f"{kind}:{ident}", {"mode": mode or "default"})


async def set_asleep(db: Database, host: str, agent_id: str, asleep: bool, by: str) -> bool:
    """`host`'s supervisor closed a member of its own to sleep, or opened it again. True when that changed something."""
    member = (
        "SELECT 1 FROM team_members m JOIN teams t ON t.id=m.team_id"
        " WHERE m.agent_id=? AND m.removed_at IS NULL AND t.host=?"
    )
    async with db.write() as c:
        if asleep:
            cur = await c.execute(
                f"INSERT INTO asleep(agent_id, host, since) SELECT ?,?,? WHERE EXISTS({member})"  # noqa: S608 (fixed text)
                " ON CONFLICT(agent_id) DO NOTHING",
                (agent_id, host, _iso(datetime.now(UTC)), agent_id, host),
            )
        else:
            cur = await c.execute(
                "DELETE FROM asleep WHERE agent_id=? AND host=?", (agent_id, host)
            )
        changed = cur.rowcount > 0
        if changed:
            what = "sleep.asleep" if asleep else "sleep.awake"
            await audit(c, by, what, agent_id, {"host": host})
    if asleep and not changed and not await db.fetchone(member, (agent_id, host)):
        raise HubError(404, "no such member on that machine")
    if asleep and changed:
        await _open_for_what_came_first(db, agent_id)
    return changed


async def _open_for_what_came_first(db: Database, agent_id: str) -> None:
    """Nobody is put to sleep with something unread that is for it (the host asks first). So what is unread now arrived in
    between, while it was still awake and would have been rung: it is opened again, whatever the message's kind."""
    from hub.delivery.inbox import (
        peek_counts,
    )  # late: that module loads the MCP tools, which load this

    if (await peek_counts(db, agent_id))["for_me"]:
        await ask_wake(db, agent_id, "system")


async def ask_wake(db: Database, agent_id: str, by: str) -> bool:
    """The Wake button: the host opens it at its next look. True when it was asleep."""
    async with db.write() as c:
        cur = await c.execute(
            "UPDATE asleep SET asked_at=? WHERE agent_id=? AND asked_at=''",
            (_iso(datetime.now(UTC)), agent_id),
        )
        if cur.rowcount:
            await audit(c, by, "sleep.wake_asked", agent_id, {})
        async with c.execute("SELECT 1 FROM asleep WHERE agent_id=?", (agent_id,)) as row:
            return await row.fetchone() is not None


async def asleep(db: Database, agent_id: str) -> bool:
    return await db.fetchone("SELECT 1 FROM asleep WHERE agent_id=?", (agent_id,)) is not None


LOUD_N = 10  # "now" this often in 24 h ...
LOUD_TIMES = (
    3  # ... and this many times what the others who used it average: "far more than others"
)


async def tell_loud(db: Database, state: Any, at: datetime | None = None) -> list[str]:
    """Part A: an agent that says "now" far more than others has its lead told, once a day. Returns who was told about."""
    from hub.teams import blockers, pipeline  # late: the pipeline reads this module's neighbours

    at = at or datetime.now(UTC)
    since, day = _iso(at - timedelta(hours=24)), timefmt.ymd(_iso(at))
    said = {
        r["sender_id"]: r["n"]
        for r in await db.fetchall(
            "SELECT sender_id, COUNT(*) AS n FROM messages WHERE ring_now=1 AND created_at>? GROUP BY sender_id",
            (since,),
        )
    }
    told = []
    for sender, n in said.items():
        others = [v for other, v in said.items() if other != sender]
        if n < LOUD_N or (others and n < LOUD_TIMES * sum(others) / len(others)):
            continue
        lead = await db.fetchone(
            "SELECT t.id, t.lead_agent_id AS lead FROM team_members m JOIN teams t ON t.id=m.team_id"
            " WHERE m.agent_id=? AND m.removed_at IS NULL AND t.status!='archived' AND t.lead_agent_id != m.agent_id",
            (sender,),
        )
        if lead is None:
            continue  # its own lead, or in no team: there is nobody above it to tell
        async with db.write() as c:  # claimed inside the write: told once a day, whoever looks
            cur = await c.execute(
                "INSERT INTO hub_state(key, value, updated_at) VALUES (?,?,?) ON CONFLICT(key) DO UPDATE"
                " SET value=excluded.value, updated_at=excluded.updated_at WHERE hub_state.value != excluded.value",
                (f"loud_now:{sender}", day, _iso(at)),
            )
            mine = cur.rowcount > 0
        if not mine:
            continue
        text = (
            f'{sender} said "now" {n} times in 24 hours, far more than others: each such message wakes its reader at once.'
            " Without it a message waits until the reader is next up."
        )
        data = {"kind": "team_loud_now", "team_id": lead["id"], "agent_id": sender}
        if await pipeline._dm(db, state, blockers.HUB, lead["lead"], text, data):  # noqa: SLF001
            told.append(sender)
    return told


async def hub_reasons(db: Database, agent_id: str, at: datetime) -> list[str]:
    """Why the hub would keep this member awake; [] when it knows of nothing."""
    me = {"me": agent_id, "fresh": _iso(at - timedelta(seconds=FORGOTTEN_S))}
    why = ["it is set to always on"] if await mode_of(db, agent_id) == ALWAYS else []
    from hub.delivery.inbox import (
        peek_counts,
    )  # late: that module loads the MCP tools, which load this
    from hub.teams import reviews  # late, for the same reason

    # "unread" is the hub's own count of what needs this agent (the doorbell's): a post it is not asked to act on never holds it
    if (await peek_counts(db, agent_id))["for_me"]:
        why.append("it has an unread message")
    checks = (
        (
            "a question it asked is still open",
            "SELECT 1 FROM owner_asks WHERE asker_id=:me AND answered_at IS NULL"
            " UNION ALL SELECT 1 FROM goal_questions WHERE asked_by=:me AND answered_at IS NULL",
        ),
        (
            "it is working on a card",
            "SELECT 1 FROM tasks t WHERE t.assignee_id=:me AND t.state='working' AND t.updated_at > :fresh"
            " AND NOT EXISTS (SELECT 1 FROM task_blockers b WHERE b.task_id=t.message_id AND b.resolved_at IS NULL)",
        ),
        (
            "a directive waits for its answer",
            "SELECT 1 FROM goal_deliveries d JOIN goals g ON g.id=d.goal_id WHERE d.agent_id=:me AND d.role='holder'"
            " AND d.superseded=0 AND d.pull_only=0 AND d.acked_at IS NULL AND d.sent_at IS NOT NULL AND g.status='active'",
        ),
    )
    if await reviews.waiting(db, agent_id, asked_only=True):  # asked again = a message that wakes
        why.append("a card waits for its verdict")
    for said, sql in checks:
        if await db.fetchone(f"{sql} LIMIT 1", me):  # noqa: S608 (fixed text; values are parameters)
            why.append(said)
    return why


async def note(db: Database, members: list[dict[str, Any]], at: datetime) -> None:
    """The practice lines for the members one machine reported."""
    for m in members:
        agent = m["agent"]
        here = [HERE.get(str(code), str(code)) for code in m.get("why") or []]
        why = "; ".join([*await hub_reasons(db, agent, at), *here])
        async with db.write() as c:  # "is it news?" is asked inside the write
            async with c.execute(
                "SELECT at, would, why FROM sleep_practice WHERE agent_id=? ORDER BY id DESC LIMIT 1",
                (agent,),
            ) as cur:
                last = await cur.fetchone()
            if last and last["why"] == why and last["at"] > _iso(at - timedelta(seconds=NOTE_S)):
                continue
            await c.execute(
                "INSERT INTO sleep_practice(at, agent_id, would, why, quiet_s) VALUES (?,?,?,?,?)",
                (_iso(at), agent, int(not why), why, m.get("quiet_s")),
            )
            await c.execute(
                "DELETE FROM sleep_practice WHERE at < ?", (_iso(at - timedelta(days=KEEP_DAYS)),)
            )


async def would_now(db: Database, at: datetime) -> list[dict[str, Any]]:
    """The members whose newest line says they would sleep, if that line still speaks of now."""
    rows = await db.fetchall(
        "SELECT p.agent_id, p.quiet_s FROM sleep_practice p WHERE p.id IN (SELECT MAX(id) FROM sleep_practice GROUP BY agent_id)"
        " AND p.would=1 AND p.at > ? ORDER BY p.agent_id",
        (_iso(at - timedelta(seconds=NOTE_S + SHOWN_S)),),
    )
    return [dict(r) for r in rows]
