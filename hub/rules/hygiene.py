# pyright: reportOptionalSubscript=false

"""The rule `pipeline_hygiene`, made real by the hub (RULES.md "Enforcement"): the board follows git and the clock, not reminders.

  apply_refs("merged")    cards named by commits that reached main go to review ("merged <sha>")
  apply_refs("deployed")  cards named by commits in a deployed range are complete ("deployed <sha>")
  sweep()                 a card in progress with no update for STALE_S while its assignee is active: one nudge and a violation;
                          more cards in progress than `max_tasks_in_flight` allows: a violation

A card is named by its hub id, or by TASK-NNN that its title carries. Blocked cards are never moved. Everything is idempotent, works
for every team, and does nothing for an assignee whose `pipeline_hygiene` rule is off. No message text is read."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import now
from hub.delivery import receipts
from hub.delivery import tasks as dtasks
from hub.rules import service as rules
from hub.teams import common as cm

STALE_S = 2 * 3600
ACTIVE_S = 20 * 60
EVENTS = {"merged": "review", "deployed": "completed"}
TASK_REF = re.compile(r"(?<![A-Za-z0-9])TASK-\d+[a-z]?(?![A-Za-z0-9])", re.I)
CARD_ID = re.compile(r"(?<![A-Za-z0-9])0[0-9A-HJKMNP-TV-Z]{25}(?![A-Za-z0-9])")
OPEN = (
    "SELECT t.message_id AS id, t.state, COALESCE(t.title, '') AS title, t.team_id, t.assignee_id, m.home_dir,"
    " (SELECT 1 FROM task_blockers b WHERE b.task_id=t.message_id AND b.resolved_at IS NULL) AS blocked"
    " FROM tasks t JOIN teams m ON m.id=t.team_id WHERE t.state IN ('submitted','working','input_required','review')"
)


@dataclass
class Applied:
    moved: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)  # "<ref>: why"


def refs_in(subjects: list[str]) -> tuple[list[str], list[str]]:
    """(card ids, TASK-NNN refs) named in commit subjects (a merge commit's subject carries the branch name)."""
    ids = dict.fromkeys(i for s in subjects for i in CARD_ID.findall(s))
    tasks = dict.fromkeys(r.upper() for s in subjects for r in TASK_REF.findall(s))
    return list(ids), list(tasks)


def _in_repo(home: str | None, repo: str) -> bool:
    h = (home or "").rstrip("/")
    return bool(h and repo) and (h == repo or h.startswith(repo + "/") or repo.startswith(h + "/"))


def _match(cards: list[Any], subjects: list[str], repo: str, out: Applied) -> list[Any]:
    ids, task_refs = refs_in(subjects)
    chosen: dict[str, Any] = {c["id"]: c for c in cards if c["id"] in ids}
    for ref in task_refs:
        word = re.compile(rf"(?<![A-Za-z0-9]){re.escape(ref)}(?![A-Za-z0-9])", re.I)
        hits = [c for c in cards if word.search(c["title"])]
        if len({c["team_id"] for c in hits}) > 1:  # task numbers are per team: the repo decides
            hits = [c for c in hits if _in_repo(c["home_dir"], repo)]
            if len({c["team_id"] for c in hits}) != 1:
                out.skipped.append(f"{ref}: cards in several teams")
                continue
        started = [c for c in hits if c["state"] != "submitted"]
        # a backlog card beside a started one with the same number is a follow-up, not the work that was merged
        for c in started or (hits if len(hits) == 1 else []):
            chosen[c["id"]] = c
    return list(chosen.values())


async def _follows_rule(db: Database, agent_id: str | None) -> bool:
    return agent_id is None or bool(await rules.value(db, agent_id, "pipeline_hygiene"))


async def apply_refs(
    db: Database,
    state: Any,
    event: str,
    sha: str,
    subjects: list[str],
    repo: str = "",
) -> Applied:
    """Move the open cards named by `subjects`. `state` (the running app) may be None: the admin CLI has no live listeners."""
    new = EVENTS[event]
    note = f"{event} {sha[:12]}"
    out = Applied()
    cards = await db.fetchall(OPEN)
    for card in _match(cards, subjects, repo.rstrip("/"), out):
        if card["blocked"]:
            out.skipped.append(f"{card['id']}: blocked")
            continue
        if card["state"] == new or not await _follows_rule(db, card["assignee_id"]):
            continue
        async with db.write() as c:
            cur = await c.execute(
                "UPDATE tasks SET state=?, updated_at=?, blocked_since=NULL WHERE message_id=? AND state=?",
                (new, now(), card["id"], card["state"]),
            )
            if cur.rowcount != 1:
                continue  # someone moved it in the meantime: theirs stands
            await audit(
                c,
                "system",
                "task.stage",
                card["id"],
                {"from": card["state"], "to": new, "note": note, "by": "git"},
            )
            posted = await dtasks._record_update(c, card["id"], "system", new, note, None)
        out.moved.append(card["id"])
        if state is not None:
            await dtasks._announce(db, state.notifier, "system", posted)
            stage = "review" if new == "review" else "complete"
            await cm.emit(
                state,
                db,
                "task.stage",
                {"task_id": card["id"], "team_id": card["team_id"], "stage": stage, "from_stage": None,
                 "assignee_id": card["assignee_id"]},
                card["team_id"],
            )  # fmt: skip
    return out


def _iso(at: datetime) -> str:
    return at.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _seconds(stamp: str | None) -> float:
    try:
        return datetime.fromisoformat((stamp or "").replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


async def _noted(db: Database, action: str, card_id: str, since: str) -> bool:
    return await db.fetchone(
        "SELECT 1 FROM audit_log WHERE action=? AND target=? AND at >= ?", (action, card_id, since)
    ) is not None  # fmt: skip


async def _mark(db: Database, action: str, card_id: str, agent_id: str) -> None:
    async with db.write() as c:
        await audit(c, "system", action, card_id, {"agent": agent_id})


async def _nudge(db: Database, state: Any, agent_id: str, ids: list[str]) -> bool:
    from hub.auth import scopes as sc
    from hub.auth.deps import AuthContext
    from hub.limits import get_limits
    from hub.messages import service as messages

    system = AuthContext("system", "system", "owner", "permanent", None, sc.ALL_SCOPES, "system")
    text = (
        f"Pipeline: card(s) {', '.join(ids[:5])} in progress with no update for over 2 hours. Move each to what is true now "
        "(review, complete, block_task), or write_handoff if you are still on it."
    )
    try:
        sent = await messages.send_dm(
            db,
            system,
            agent_id,
            text,
            data={"kind": "pipeline_stale", "tasks": ids[:5]},
            limits=get_limits(state),
        )
        await messages.notify_committed(state, db, sent, "system")
        return True
    except Exception:  # noqa: BLE001  (tried again at the next pass)
        cm.log.warning("stale card nudge failed", extra={"to": agent_id})
        return False


async def sweep(db: Database, state: Any, at: datetime | None = None) -> list[str]:
    """One pass. Returns the agents nudged."""
    from hub.limits import Limits

    if await Limits.is_paused(db):
        return []
    at = at or datetime.now(UTC)
    working = await db.fetchall(
        "SELECT t.message_id AS id, t.assignee_id, t.updated_at, t.claimed_at FROM tasks t JOIN teams m ON m.id=t.team_id"
        " WHERE t.state='working' AND t.assignee_id IS NOT NULL AND m.status='running'"
        " ORDER BY t.assignee_id, t.claimed_at"
    )
    by_agent: dict[str, list[Any]] = {}
    for card in working:
        by_agent.setdefault(card["assignee_id"], []).append(card)
    nudged: list[str] = []
    old = _iso(at - timedelta(seconds=STALE_S))
    for agent_id, cards in by_agent.items():
        if not await _follows_rule(db, agent_id):
            continue
        limit = await rules.value(db, agent_id, "max_tasks_in_flight")
        if isinstance(limit, int) and not isinstance(limit, bool) and len(cards) > limit >= 1:
            newest = cards[-1]
            if not await _noted(db, "task.over_limit", newest["id"], newest["claimed_at"] or ""):
                await rules.record_violation(
                    db, agent_id, "max_tasks_in_flight",
                    f"{len(cards)} cards in progress (limit {limit}); the newest is {newest['id']}", "hub",
                )  # fmt: skip
                await _mark(db, "task.over_limit", newest["id"], agent_id)
        stale = [
            c["id"] for c in cards
            if c["updated_at"] < old and not await _noted(db, "task.stale_nudge", c["id"], c["updated_at"])
        ]  # fmt: skip
        if (
            not stale
            or at.timestamp() - _seconds(await receipts.activity_at(db, agent_id)) >= ACTIVE_S
        ):
            continue
        if await _nudge(db, state, agent_id, stale):
            for card_id in stale:
                await _mark(db, "task.stale_nudge", card_id, agent_id)
                await rules.record_violation(
                    db,
                    agent_id,
                    "pipeline_hygiene",
                    f"card {card_id} had no update for over 2 hours",
                    "hub",
                )
            nudged.append(agent_id)
    return nudged
