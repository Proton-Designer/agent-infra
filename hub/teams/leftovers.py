"""LEFTOVERS (item 35): what stays on the hub's pages because nobody says it is over.

* A project whose every card has been done for a day: Ayman is asked "Finished?". Without an answer it closes after seven days.
* A member gone for two days with no work: he is asked once; it leaves the team only on his tap.
* The restart drill older than its month and a week: the lead of the hub's own team is told, once per last run.

The two questions are ordinary questions on Home (owner_asks, asker `system`), so the buttons are the ones he knows. Nothing is
pushed to him. Closing keeps everything (Reopen and Undo work as ever); a member he takes off can be added again, its token stays.
All of it is one switch, HUB_LEFTOVERS, off by default."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from hub.console.text import clean
from hub.db.conn import Database
from hub.db.util import new_id
from hub.limits import Limits
from hub.machines import vitals
from hub.messages import system_posts
from hub.teams import ask_owner

log = logging.getLogger("hub.leftovers")

KEY = "leftover:"
REPLY = "hub"  # owner_asks.reply_message_id: the hub reads the answer itself, no message is sent
OPEN_AT_ONCE = 3
DONE_FOR = timedelta(days=1)
CLOSE_AFTER = timedelta(days=7)
GONE_FOR = timedelta(days=2)
MEMBER_WAIT = timedelta(days=7)  # unanswered, it stays: only his tap takes a member off
DRILL_OLD = timedelta(days=38)  # monthly, and a week's grace
OPEN_WORK = "('submitted','working','input_required','review')"
TEAM = "agent-hub"
YES_CLOSE, KEEP_OPEN = "Yes, close it", "Keep it open"
TAKE_OFF, KEEP = "Take it off", "Keep it"


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


async def _finished(db: Database, now: datetime) -> dict[str, dict[str, Any]]:
    """{project id: {title, cards}}: active, every card done, none touched for a day."""
    rows = await db.fetchall(
        "SELECT g.id, g.title, COUNT(*) AS cards FROM goals g JOIN tasks t ON t.goal_id=g.id AND t.state!='canceled'"
        " WHERE g.status='active' AND g.archived_at IS NULL GROUP BY g.id"
        " HAVING SUM(t.state!='completed')=0 AND MAX(t.updated_at) < ? ORDER BY MAX(t.updated_at)",
        (_iso(now - DONE_FOR),),
    )
    return {r["id"]: {"title": r["title"], "cards": r["cards"]} for r in rows}


async def _gone(db: Database, now: datetime) -> dict[str, dict[str, Any]]:
    """{"team:agent": {days, heard}}: a local member of a running team, not its lead, with no session for two days, holding
    nothing and not asleep. A silence that began on purpose does not count: the member was woken, or its team started again
    (or was edited), less than two days ago."""
    if now - vitals.back_since() < timedelta(hours=1):
        return {}  # the hub has just come back: everybody looks gone
    rows = await db.fetchall(
        "SELECT m.team_id, m.agent_id, p.heartbeat_at AS heard FROM team_members m"
        " JOIN teams t ON t.id=m.team_id AND t.status='running'"
        " JOIN agents a ON a.id=m.agent_id AND a.revoked_at IS NULL AND a.kind='claude_code'"
        " JOIN presence p ON p.agent_id=m.agent_id"
        " WHERE m.removed_at IS NULL AND m.agent_id != COALESCE(t.lead_agent_id,'') AND p.connected=0 AND p.heartbeat_at < ?"
        " AND t.updated_at < ? AND NOT EXISTS (SELECT 1 FROM asleep z WHERE z.agent_id=m.agent_id)"
        " AND NOT EXISTS (SELECT 1 FROM audit_log l WHERE l.action='sleep.awake' AND l.target=m.agent_id AND l.at >= ?)"
        f" AND NOT EXISTS (SELECT 1 FROM tasks k WHERE k.assignee_id=m.agent_id AND k.state IN {OPEN_WORK})"
        " AND NOT EXISTS (SELECT 1 FROM both_card_reviews r JOIN tasks k ON k.message_id=r.task_id AND k.state='review'"
        " WHERE r.reviewer_id=m.agent_id AND r.verdict IS NULL)",
        (_iso(now - GONE_FOR),) * 3,
    )
    out = {}
    for r in rows:
        heard = datetime.fromisoformat(r["heard"])
        out[f"{r['team_id']}:{r['agent_id']}"] = {"days": (now - heard).days, "heard": r["heard"]}
    return out


def _question(kind: str, who: str, facts: dict[str, Any]) -> tuple[str, list[str], str, timedelta]:
    if kind == "goal":
        title = clean(facts["title"], 100)
        return (
            f"Finished? “{title}”: all {facts['cards']} cards are done. With no answer it closes in 7 days.",
            [YES_CLOSE, KEEP_OPEN],
            YES_CLOSE,
            CLOSE_AFTER,
        )
    team, agent = who.split(":", 1)
    return (
        f"{agent} ({team}) has been gone {facts['days']} days and holds no work. Take it off the team? With no answer it stays.",
        [TAKE_OFF, KEEP],
        KEEP,
        MEMBER_WAIT,
    )


async def _put(c: Any, key: str, value: dict[str, Any], at: str) -> None:
    await c.execute(
        "INSERT INTO hub_state(key, value, updated_at) VALUES (?,?,?) ON CONFLICT(key) DO UPDATE"
        " SET value=excluded.value, updated_at=excluded.updated_at",
        (key, json.dumps(value), at),
    )


async def _ask(db: Database, kind: str, who: str, facts: dict[str, Any], now: datetime) -> None:
    question, options, default, wait = _question(kind, who, facts)
    ask_id = new_id()
    async with db.write() as c:
        await system_posts._ensure_dm(c, "system", system_posts.OWNER)  # noqa: SLF001  the asker is there on a new hub too
        await c.execute(
            "INSERT INTO owner_asks(id, asker_id, question, options, default_option, deadline, created_at, reply_message_id)"
            " VALUES (?,'system',?,?,?,?,?,?)",
            (ask_id, question, json.dumps(options), default, _iso(now + wait), _iso(now), REPLY),
        )
        await _put(c, f"{KEY}{kind}:{who}", {"ask": ask_id, **facts}, _iso(now))


async def _close(db: Database, state: Any, project: str, by_him: bool, now: datetime) -> None:
    from hub.projects import service as projects

    if by_him:  # his own tap: the same as his press of Done
        await projects.set_done(db, state, ask_owner._voice("ayman"), project, True, now)  # noqa: SLF001
        return
    # nobody answered: closed and recorded, and nothing is withdrawn or sent
    ctx = ask_owner._voice("default")  # noqa: SLF001
    async with db.write() as c:
        before = await projects._snapshot(c, project)  # noqa: SLF001
        await c.execute("UPDATE goals SET status='done' WHERE id=? AND status='active'", (project,))
        await projects._bump(c, project, now)  # noqa: SLF001
        await projects._record(c, ctx, project, "done", before, now)  # noqa: SLF001


async def _settle(
    db: Database, state: Any, now: datetime, still: dict[str, dict[str, dict[str, Any]]], held: bool
) -> int:
    """Carry out what was answered (or what is due by default). Returns how many questions are still open."""
    open_ = 0
    rows = await db.fetchall("SELECT key, value FROM hub_state WHERE key LIKE ?", (KEY + "%",))
    for r in rows:
        kind, _, who = r["key"][len(KEY) :].partition(":")
        if kind not in still:
            continue
        kept = json.loads(r["value"])
        here = still[kind].get(who)
        if "answer" in kept:
            # answered for good. Asked again only when there is something new: more cards done, or it was heard and went again
            mark = "cards" if kind == "goal" else "heard"
            if here and here[mark] != kept.get(mark):
                async with db.write() as c:
                    await c.execute("DELETE FROM hub_state WHERE key=?", (r["key"],))
            continue
        ask = await db.fetchone("SELECT * FROM owner_asks WHERE id=?", (kept["ask"],))
        if ask is None or (here is None and ask["answered_at"] is None):
            # no longer so (a new card, it came back): the question is taken away
            async with db.write() as c:
                cur = await c.execute(
                    "DELETE FROM owner_asks WHERE id=? AND answered_at IS NULL", (kept["ask"],)
                )
                # nothing taken away: he answered between the read and this write, so the record stays for the next pass
                if ask is None or cur.rowcount:
                    await c.execute("DELETE FROM hub_state WHERE key=?", (r["key"],))
            continue
        answer, by = ask["answer"], ask["answered_by"]
        if ask["answered_at"] is None:
            if held or ask["deadline"] > _iso(now):
                open_ += 1
                continue
            answer, by = ask["default_option"], "default"
            async with db.write() as c:
                cur = await c.execute(
                    "UPDATE owner_asks SET answer=?, answered_by=?, answered_at=? WHERE id=? AND answered_at IS NULL",
                    (answer, by, _iso(now), kept["ask"]),
                )
            if (
                not cur.rowcount
            ):  # his answer landed first: never the default over it, the next pass reads it
                open_ += 1
                continue
        try:
            if here is not None and answer == YES_CLOSE:
                await _close(db, state, who, by == "ayman", now)
            elif here is not None and answer == TAKE_OFF and by == "ayman":
                from hub.teams import service as teams

                team, agent = who.split(":", 1)
                await teams.remove_member(db, state, ask_owner._voice("ayman"), team, agent)  # noqa: SLF001
        except Exception:  # noqa: BLE001  said in the log, and tried again at the next sweep
            log.exception("leftover %s could not be carried out", r["key"])
            continue
        async with db.write() as c:
            await _put(c, r["key"], {**kept, "answer": answer, "by": by}, _iso(now))
    return open_


async def _drill(db: Database, state: Any, now: datetime) -> bool:
    from hub.console.dod import evidence_dir
    from hub.teams import blockers, pipeline

    files = sorted(evidence_dir(state.settings).glob("drill-restart-*.txt"), key=lambda p: p.name)
    if not files:
        return False
    stamp = files[-1].stem.removeprefix("drill-restart-")[:8]
    try:
        ran = datetime.strptime(stamp, "%Y%m%d").replace(tzinfo=UTC)
    except ValueError:
        return False
    lead = await db.fetchone("SELECT lead_agent_id FROM teams WHERE id=?", (TEAM,))
    if now - ran <= DRILL_OLD or lead is None or not lead["lead_agent_id"]:
        return False
    async with db.write() as c:  # claimed inside the write: told once per last run
        cur = await c.execute(
            "INSERT INTO hub_state(key, value, updated_at) VALUES (?,?,?) ON CONFLICT(key) DO UPDATE"
            " SET value=excluded.value, updated_at=excluded.updated_at WHERE hub_state.value != excluded.value",
            (KEY + "drill", files[-1].name, _iso(now)),
        )
        if cur.rowcount < 1:
            return False
    text = (
        f"The restart drill last ran {(now - ran).days} days ago, and it is due every month: its weekly job waits for a quiet "
        "night and has not had one. Make one quiet, or run scripts/drill-restart.sh at a time you choose."
    )
    return await pipeline._dm(
        db, state, blockers.HUB, lead["lead_agent_id"], text, {"kind": "drill_overdue"}
    )  # noqa: SLF001


async def sweep(db: Database, state: Any, at: datetime | None = None) -> int:
    """One pass; returns how many questions were newly asked."""
    if not getattr(state.settings, "leftovers", False) or await Limits.is_paused(db):
        return 0
    at = at or datetime.now(UTC)
    held = await _held()
    still = {"goal": await _finished(db, at), "member": await _gone(db, at)}
    open_ = await _settle(db, state, at, still, held)
    known = {
        r["key"]
        for r in await db.fetchall("SELECT key FROM hub_state WHERE key LIKE ?", (KEY + "%",))
    }
    asked = 0
    for kind, found in still.items():
        for who, facts in found.items():
            if open_ + asked >= OPEN_AT_ONCE:
                break
            if f"{KEY}{kind}:{who}" not in known:
                await _ask(db, kind, who, facts, at)
                asked += 1
    await _drill(db, state, at)
    return asked


async def _held() -> bool:
    from hub import clockguard

    return await clockguard.holds()  # a jumped clock would make every default due
