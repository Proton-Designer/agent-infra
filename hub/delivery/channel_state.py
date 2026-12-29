"""CHANNEL-PLUGIN: what each session says about its channel, and what the hub does with it.

A session's hub_channel reports `{wanted, registered, via, reason}` (PUT /v1/agents/me/channel, command-line facts only, never content)
at start and every REPORT_S. The hub keeps the last report per agent (hub_state `channel:<agent>`).
- Rung 1 of the wake ladder is "the push at send time". It counts as delivered only when the session PROVED it showed the message:
  its hooks read the transcript for channel-displayed ids and tell the hub (inbox.record_displayed). `settle_shown` ends the ladder
  item of such a message; everything else keeps climbing (doorbell and hook drain are the fallback, never assumed away).
- Health: a session that wanted a channel and is not registered, or whose report went stale, is named by `problems` and `line`."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field

from hub.auth.deps import AuthContext, get_db, require_scope
from hub.auth.tokens import in_seconds
from hub.db.conn import Database
from hub.db.util import now

REPORT_S = 60
UNCONFIRM_S = (
    600  # messages this old, and none ever shown in the session: the channel is not carrying
)
STALE_S = (
    4 * REPORT_S
)  # a live session reports every REPORT_S: four missed reports = it is gone or wedged
router = APIRouter(prefix="/v1/agents", tags=["channel"])


class ChannelReport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    wanted: bool
    registered: bool
    via: str = Field(default="", max_length=12, pattern=r"^(plugin|dev)?$")
    reason: str = Field(default="", max_length=80)


@router.put("/me/channel")
async def report(
    body: ChannelReport,
    ctx: AuthContext = Depends(require_scope("hub:read")),
    db: Database = Depends(get_db),
) -> dict[str, bool]:
    value = json.dumps({**body.model_dump(), "at": now()})
    async with db.write() as c:
        await c.execute(
            "INSERT INTO hub_state(key, value, updated_at) VALUES (?,?,?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (f"channel:{ctx.agent_id}", value, now()),
        )
    return {"ok": True}


def _t(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


async def states(db: Database) -> dict[str, dict[str, Any]]:
    rows = await db.fetchall("SELECT key, value FROM hub_state WHERE key LIKE 'channel:%'")
    return {r["key"].split(":", 1)[1]: json.loads(r["value"]) for r in rows}


async def problems(db: Database, at: datetime | None = None) -> list[dict[str, str]]:
    """Sessions that should have a channel and do not: [{agent, why}]. Ordered by agent."""
    at = at or datetime.now(UTC)
    out = []
    for agent, s in sorted((await states(db)).items()):
        if not s.get("wanted"):
            continue
        if not s.get("registered"):
            out.append({"agent": agent, "why": s.get("reason") or "not registered"})
        elif at - _t(s["at"]) > timedelta(seconds=STALE_S):
            out.append({"agent": agent, "why": "no report for over 4 minutes"})
        elif await _unconfirmed(db, agent, at):
            out.append(
                {
                    "agent": agent,
                    "why": "registered by its command line, but no message was ever shown in it",
                }
            )
    return out


async def _unconfirmed(db: Database, agent: str, at: datetime) -> bool:
    """The command line says registered, but the channel never carried anything the session could show: the agent has had messages
    for UNCONFIRM_S and its hooks never reported one displayed (a plugin that is not enabled or is blocked reads like this)."""
    shown = await db.fetchone("SELECT value FROM hub_state WHERE key=?", (f"displayed:{agent}",))
    if shown and json.loads(shown["value"]):
        return False
    old = (
        (at - timedelta(seconds=UNCONFIRM_S))
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )
    return (
        await db.fetchone(
            "SELECT 1 FROM ladder_items WHERE agent_id=? AND created_at < ? LIMIT 1", (agent, old)
        )
        is not None
    )


async def line(db: Database, at: datetime | None = None) -> str:
    """One line for the briefing ("" when every session that wants a channel has one)."""
    bad = await problems(db, at)
    if not bad:
        return ""
    names = ", ".join(f"{p['agent']} ({p['why']})" for p in bad[:5])
    return (
        f"Channel not live where it should be: {names}. Those sessions keep the doorbell and hook drain. "
        "(Registration is read from the session's command line; a plugin that is not enabled still reads as registered.)"
    )


SETTLE_S = 10  # a push needs a moment to show up in the session's transcript, which is where "displayed" is read from


def settling_sql(me: str = ":me") -> str:
    """Over `m`, with `settling_params`: the hub is pushing `m` into a live session of `me` right now, so a nudge about it would
    only say what the push says. After SETTLE_S a message that was not reported displayed counts like any other."""
    return (
        f"(EXISTS (SELECT 1 FROM hub_state ch WHERE ch.key='channel:' || {me} AND ch.updated_at > :settle_live"
        " AND json_extract(ch.value,'$.registered')=1) AND (m.created_at > :settle_at"
        f" OR EXISTS (SELECT 1 FROM receipt_events sr WHERE sr.room_id=m.room_id AND sr.agent_id={me} AND sr.kind='delivered'"
        " AND sr.seq=m.seq AND sr.at > :settle_at)))"
    )


def settling_params() -> dict[str, str]:
    return {"settle_live": in_seconds(-STALE_S), "settle_at": in_seconds(-SETTLE_S)}


# over `ladder_items`: its reader's session displayed the message
SHOWN_SQL = (
    "EXISTS (SELECT 1 FROM messages sm, hub_state hs, json_each(hs.value) j WHERE sm.seq=ladder_items.seq"
    " AND hs.key='displayed:' || ladder_items.agent_id AND j.value=sm.id)"
)


async def settle_shown(c: Any, at: datetime) -> int:
    """End the ladder item of every message its reader proved it displayed (hub_state `displayed:<agent>`, written from the session's
    own transcript). Returns how many items were settled. Runs inside the caller's transaction `c`, in one statement."""
    cur = await c.execute(
        "UPDATE ladder_items SET done_at=?, due_at=NULL, fired=CASE WHEN fired='' THEN '1' ELSE fired || ',1' END"
        f" WHERE done_at IS NULL AND {SHOWN_SQL}",
        (at.isoformat(timespec="milliseconds").replace("+00:00", "Z"),),
    )
    return cur.rowcount
