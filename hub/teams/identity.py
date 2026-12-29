"""Team members and their hub identity (TASK-204): what the host supervisor needs (who is on the hub right now) and what it reports
(a member relaunched to get its identity back -> one line in the team room and in #ops). The line is built here from ids only."""

from __future__ import annotations

import contextlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any

from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import new_id, now
from hub.messages import attention, system_posts

LIVE_S = 120  # a heartbeat, a use of its own token or a state beacon this recent = on the hub
NOTE_EVERY_S = 600  # at most one line per member in this window


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


async def live_map(
    db: Database, agent_ids: list[str], at: datetime | None = None
) -> dict[str, bool]:
    """agent id -> is it on the hub AS that agent. EMPTY while the hub is paused: silence then says nothing about the member.

    Presence alone is not enough: a member started with push off has no live stream, and when idle nothing heartbeats, while it
    goes on using its own token (context reports, inbox peeks). Every signal here is tied to the agent by its token. The one
    definition of "on the hub" for the team supervisor and directive escalation; `at` = the moment asked about (default now)."""
    from hub.limits import Limits

    if not agent_ids or await Limits.is_paused(db):
        return {}
    marks = ",".join("?" * len(agent_ids))
    at = at or datetime.now(UTC)
    since = _iso(at - timedelta(seconds=LIVE_S))
    rows = await db.fetchall(
        f"SELECT agent_id FROM presence WHERE agent_id IN ({marks}) AND (connected=1 OR heartbeat_at > ?)"  # noqa: S608
        f" UNION SELECT agent_id FROM tokens WHERE agent_id IN ({marks}) AND last_used_at > ?"
        " AND revoked_at IS NULL AND (expires_at IS NULL OR expires_at > ?)"
        f" UNION SELECT agent_id FROM agent_beacons WHERE agent_id IN ({marks}) AND at > ? AND state != 'stopped'",
        (*agent_ids, since, *agent_ids, since, _iso(at), *agent_ids, since),
    )
    on = {r["agent_id"] for r in rows}
    return {a: a in on for a in agent_ids}


async def note_relaunch(db: Database, state: Any, team: Any, agent_id: str) -> bool:
    """Post the one line (team room + Ayman) and audit it. False when one was posted for this member in the last 10 minutes."""
    text = f"{agent_id} ({team['name']}) was running without its hub identity and was restarted with it (same session)."
    data = json.dumps(
        {"kind": "team_identity_restored", "team_id": team["id"], "agent_id": agent_id}
    )
    posted: list[tuple[str, int]] = []
    async with db.write() as c:
        row = await db.fetchone(
            "SELECT identity_noted_at FROM team_member_state WHERE team_id=? AND agent_id=?",
            (team["id"], agent_id),
        )
        last = row["identity_noted_at"] if row else None
        if (
            last
            and (
                datetime.now(UTC) - datetime.fromisoformat(last.replace("Z", "+00:00"))
            ).total_seconds()
            < NOTE_EVERY_S
        ):
            return False
        await c.execute(
            "UPDATE team_member_state SET identity_noted_at=? WHERE team_id=? AND agent_id=?",
            (now(), team["id"], agent_id),
        )
        if room := team[
            "room_id"
        ]:  # the team's own room, and Ayman; not #ops (a team name is not for every agent)
            cur = await c.execute(
                "INSERT INTO messages(id, room_id, sender_id, kind, body, data, created_at)"
                " SELECT ?, id, 'system', 'system', ?, ?, ? FROM rooms WHERE id=?",
                (new_id(), text, data, now(), room),
            )
            if cur.rowcount and cur.lastrowid:
                posted.append((room, cur.lastrowid))
        owner_seq = await system_posts.dispatch_owner(
            c, text, json.loads(data), cls=attention.REPORT
        )
        if owner_seq:
            posted.append((system_posts.OWNER_ROOM, owner_seq))
        await audit(c, None, "team.identity.restored", agent_id, {"team": team["id"]})
    notifier = getattr(state, "notifier", None)
    if notifier is not None:
        for room, seq in posted:
            with contextlib.suppress(Exception):
                await notifier.publish(room, seq, [])
    return True
