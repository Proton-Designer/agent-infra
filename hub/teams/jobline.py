"""RM-4: what the supervisor of a host writes beside agent-job's queue so the queue can rank its jobs by their cards, without
the hub: per open card of a team on that host its team, whether it is urgent (and who marked it), whether somebody waits on it
(it is in review and a verdict that was asked for is still missing, or another open card is blocked on it),
and the branches bound to it; per team its lead and members, and per member the card taken up last and still in progress (for a
job whose branch names none). Ids, repository paths and branch names only; no title and no text of a card."""

from datetime import UTC, datetime, timedelta
from typing import Any

from hub.db.conn import Database

TAKEN_S = 86400  # a card left in progress longer says nothing about what its member is doing now

OPEN = "('submitted','working','input_required','review')"
# "marked by Ayman or a lead": whoever changed the priority last (its audit row), else whoever posted the card
_CARDS = (
    "SELECT t.message_id AS id, t.team_id, t.state, t.priority, m.sender_id, b.id AS blocked,"  # noqa: S608 (fixed text)
    # an approved card that only waits for its release is not waited on: nobody is held up by it
    " EXISTS(SELECT 1 FROM both_card_reviews v WHERE v.task_id=t.message_id AND v.sha='' AND v.verdict IS NULL"
    " AND v.requested_at!='') AS asked,"
    " EXISTS(SELECT 1 FROM teams l WHERE l.lead_agent_id=m.sender_id AND l.status!='archived') AS by_lead,"
    " (SELECT json_extract(a.detail,'$.by') FROM audit_log a WHERE a.target=t.message_id"
    " AND a.action='task.priority' ORDER BY a.rowid DESC LIMIT 1) AS marked,"
    " EXISTS(SELECT 1 FROM task_blockers w JOIN tasks o ON o.message_id=w.task_id WHERE w.resolved_at IS NULL"
    f" AND w.until_kind='card' AND w.until_id=t.message_id AND o.state IN {OPEN}) AS awaited"
    " FROM tasks t JOIN messages m ON m.id=t.message_id JOIN teams tm ON tm.id=t.team_id"
    " LEFT JOIN task_blockers b ON b.task_id=t.message_id AND b.resolved_at IS NULL"
    f" WHERE tm.host=? AND tm.status!='archived' AND t.state IN {OPEN}"
)


# a card in progress was last moved INTO progress; members leave old ones there, so the newest wins
_DOING = (
    "SELECT assignee_id, id FROM (SELECT t.assignee_id, t.message_id AS id, COALESCE("  # noqa: S608 (fixed text)
    " (SELECT MAX(a.at) FROM audit_log a WHERE a.target=t.message_id AND a.action='task.stage'), t.claimed_at, t.updated_at) AS taken"
    " FROM tasks t JOIN teams tm ON tm.id=t.team_id"
    " WHERE tm.host=? AND tm.status!='archived' AND t.state='working' AND t.assignee_id IS NOT NULL)"
    " WHERE taken>=? ORDER BY taken"
)


async def for_host(db: Database, host: str) -> dict[str, Any]:
    cards: dict[str, Any] = {}
    for r in await db.fetchall(_CARDS, (host,)):
        urgent = ""
        if r["priority"] == "urgent":
            poster = "owner" if r["sender_id"] == "ayman" else "lead" if r["by_lead"] else ""
            urgent = r["marked"] or poster
        in_review = r["state"] == "review" and r["blocked"] is None and r["asked"]
        cards[r["id"]] = {
            "team": r["team_id"],
            "urgent": urgent,
            "waited": bool(in_review or r["awaited"]),
        }
    branches: dict[str, dict[str, str]] = {}
    for r in await db.fetchall(
        "SELECT repo, branch, task_id FROM card_branches WHERE task_id IS NOT NULL"
    ):
        if r["task_id"] in cards:
            branches.setdefault(r["repo"], {})[r["branch"]] = r["task_id"]
    members = {
        r["agent_id"]: r["team_id"]
        for r in await db.fetchall(
            "SELECT mm.agent_id, mm.team_id FROM team_members mm JOIN teams tm ON tm.id=mm.team_id"
            " WHERE mm.removed_at IS NULL AND tm.host=? AND tm.status!='archived'",
            (host,),
        )
    }
    leads = {
        r["id"]: r["lead_agent_id"]
        for r in await db.fetchall(
            "SELECT id, lead_agent_id FROM teams WHERE host=? AND status!='archived' AND lead_agent_id IS NOT NULL",
            (host,),
        )
    }
    since = (
        (datetime.now(UTC) - timedelta(seconds=TAKEN_S))
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )
    doing = {r["assignee_id"]: r["id"] for r in await db.fetchall(_DOING, (host, since))}
    return {
        "cards": cards,
        "branches": branches,
        "members": members,
        "leads": leads,
        "doing": doing,
    }
