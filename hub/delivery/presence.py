"""Presence: status, heartbeats, live-connection tracking (docs/20 §4, §6).

An agent is effectively `offline` when it has no live stream AND no heartbeat in 120 s AND its host does not see it
(a team member in a long turn sends no heartbeat; its host reports it every 30 s).
"""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any

from hub.auth.tokens import in_seconds
from hub.db.conn import Database
from hub.db.util import now
from hub.delivery import queue
from hub.delivery.notify import Notifier

STALE_S = 120
POLL_THROTTLE_S = 5.0  # an inbox long-poll loop refreshes presence at most this often
SESSION_TTL_S = 12 * 3600
SETTABLE = ("idle", "busy", "blocked", "away")
# What starts a turn is not always a task: a hub message, a finished background job and the doorbell's fixed line reach a session as its
# prompt, and the prompt hook reports a prompt's first line. Judged here, so it holds for every client, whatever its plugin version.
NOT_A_TASK = re.compile(
    r"\s*(?:<(?:channel|task-notification|system-reminder)\b|\[SYSTEM NOTIFICATION|Check your hub inbox: )"
)
# public/external identities get a reduced view: no presence events (docs/50 §3)
PRESENCE_TIERS = frozenset({"owner", "local"})


def stale_cutoff() -> str:
    return in_seconds(-STALE_S)


def offline_event(agent_id: str) -> dict[str, Any]:
    return {
        "agent_id": agent_id,
        "status": "offline",
        "task": None,
        "eta": None,
        "trust": "untrusted_peer_content",
    }


class Presence:
    def __init__(self, db: Database, notifier: Notifier) -> None:
        self.db, self.notifier = db, notifier
        self._conns: dict[str, int] = {}
        self._polled: dict[str, float] = {}  # agent id -> monotonic time of the last poll heartbeat

    async def reset(self) -> None:
        """Process start: no connections survive a restart."""
        async with self.db.write() as c:
            await c.execute("UPDATE presence SET connected=0")

    async def changed(self, agent_id: str) -> None:
        """Tell the watchers what an agent's state is now (it fell asleep, or woke)."""
        await self._announce(agent_id)

    async def _announce(self, agent_id: str) -> None:
        row = await self.db.fetchone(
            "SELECT status, task, eta, connected, heartbeat_at FROM presence WHERE agent_id=?",
            (agent_id,),
        )
        if row is None:
            return
        live = bool(row["connected"]) or (row["heartbeat_at"] or "") > stale_cutoff()
        status = row["status"] if live else "offline"
        if await self.db.fetchone("SELECT 1 FROM asleep WHERE agent_id=?", (agent_id,)):
            status = "asleep"
        data = {
            "agent_id": agent_id,
            "status": status,
            "task": row["task"],
            "eta": row["eta"],
            "trust": "untrusted_peer_content",  # task/eta are free text written by the agent
        }
        await self.notifier.emit("presence", data, None, PRESENCE_TIERS)

    # connect/disconnect run inside stream handlers that the server cancels when a client drops.
    # A cancel landing mid-transaction would abort the rollback and wedge the shared connection
    # ("cannot start a transaction within a transaction"), so the DB work is shielded.
    async def connect(self, agent_id: str, kind: str) -> None:
        await asyncio.shield(self._connect(agent_id, kind))

    async def disconnect(self, agent_id: str) -> None:
        await asyncio.shield(self._disconnect(agent_id))

    async def _connect(self, agent_id: str, kind: str) -> None:
        self._conns[agent_id] = self._conns.get(agent_id, 0) + 1
        if self._conns[agent_id] == 1:
            async with self.db.write() as c:
                await c.execute(
                    "UPDATE presence SET connected=1, connection_kind=?, heartbeat_at=?,"
                    " status=CASE WHEN status='offline' THEN 'idle' ELSE status END"
                    " WHERE agent_id=?",
                    (kind, now(), agent_id),
                )
            await self._announce(agent_id)

    async def _disconnect(self, agent_id: str) -> None:
        n = self._conns.get(agent_id, 0) - 1
        if n > 0:
            self._conns[agent_id] = n
            return
        self._conns.pop(agent_id, None)
        async with self.db.write() as c:
            await c.execute(
                "UPDATE presence SET connected=0, heartbeat_at=? WHERE agent_id=?",
                (now(), agent_id),
            )
        await self._announce(agent_id)

    async def set_status(
        self, agent_id: str, status: str, task: str | None, eta: str | None
    ) -> dict[str, Any]:
        """Also counts as a heartbeat. A `task` that is only what woke the agent leaves the task it had."""
        if task and NOT_A_TASK.match(task):
            row = await self.db.fetchone("SELECT task FROM presence WHERE agent_id=?", (agent_id,))
            before = row["task"] if row else None
            task = None if before and NOT_A_TASK.match(before) else before
        await self._touch(agent_id, status, task, eta)
        await queue.turn(self.db, agent_id, status)  # TASK-213: how long turns take
        await self._announce(agent_id)
        return {"agent_id": agent_id, "status": status, "task": task, "eta": eta}

    async def heartbeat(self, agent_id: str, kind: str | None = None) -> None:
        """A sign of life. `kind` (e.g. 'channel' for an inbox long-poll) is recorded as the connection kind
        unless a real stream is open; polls are throttled so a busy loop writes at most every POLL_THROTTLE_S."""
        if kind is not None:
            t = time.monotonic()
            if t - self._polled.get(agent_id, -1e9) < POLL_THROTTLE_S:
                return
            self._polled[agent_id] = t
        before = await self.db.fetchone(
            "SELECT status, connected, heartbeat_at FROM presence WHERE agent_id=?", (agent_id,)
        )
        was_live = before is not None and (
            bool(before["connected"]) or (before["heartbeat_at"] or "") > stale_cutoff()
        )
        await self._touch(agent_id, None, None, None, kind)
        if not was_live:
            await self._announce(agent_id)

    async def _touch(
        self,
        agent_id: str,
        status: str | None,
        task: str | None,
        eta: str | None,
        kind: str | None = None,
    ) -> None:
        ts = now()
        async with self.db.write() as c:
            if status is None:
                await c.execute(
                    "UPDATE presence SET heartbeat_at=?,"
                    " status=CASE WHEN status='offline' THEN 'idle' ELSE status END,"
                    " connection_kind=CASE WHEN connected=0 AND ? IS NOT NULL THEN ? ELSE connection_kind END"
                    " WHERE agent_id=?",
                    (ts, kind, kind, agent_id),
                )
            else:
                await c.execute(
                    "UPDATE presence SET status=?, task=?, eta=?, heartbeat_at=? WHERE agent_id=?",
                    (status, task, eta, ts, agent_id),
                )
            # Session identities live 12 h from their last heartbeat; children (2 h) do not extend.
            exp = in_seconds(SESSION_TTL_S)
            cur = await c.execute(
                "UPDATE agents SET expires_at=? WHERE id=? AND lifecycle='session'"
                " AND revoked_at IS NULL AND expires_at IS NOT NULL AND expires_at < ?",
                (exp, agent_id, exp),
            )
            if cur.rowcount:
                await c.execute(
                    "UPDATE tokens SET expires_at=? WHERE agent_id=? AND revoked_at IS NULL"
                    " AND expires_at IS NOT NULL",
                    (exp, agent_id),
                )

    async def sweep_stale(self) -> list[str]:
        """Flip agents with no stream and no recent heartbeat to offline, unless their host sees them: those take the host's word
        (busy or idle). Returns the ids that went offline."""
        host = queue.host_state_sql("presence.agent_id", "presence.status", ":host")
        stale = (
            "connected=0 AND status != 'offline' AND (heartbeat_at IS NULL OR heartbeat_at <= :cut)"
            f" AND status != {host}"
            " AND NOT EXISTS (SELECT 1 FROM asleep z WHERE z.agent_id = presence.agent_id)"
        )
        at = {"cut": stale_cutoff(), "host": in_seconds(-queue.SUPERVISOR_FRESH_S)}
        rows: list[Any] = []
        # asked on every pass: no write turn when nobody is stale
        if await self.db.fetchone(f"SELECT 1 FROM presence WHERE {stale}", at):  # noqa: S608 (fixed text)
            async with self.db.write() as c:
                # judged where it is written: one that connected a moment ago is not switched off
                async with c.execute(
                    f"UPDATE presence SET status={host} WHERE {stale}"  # noqa: S608
                    " RETURNING agent_id, status, task",
                    at,
                ) as cur:
                    rows = list(await cur.fetchall())
            for r in rows:
                gone = r["status"] == "offline"
                data = {
                    **offline_event(r["agent_id"]),
                    "status": r["status"],
                    "task": None if gone else r["task"],
                }
                await self.notifier.emit("presence", data, None)
        return [r["agent_id"] for r in rows if r["status"] == "offline"]
