"""B3 (phase 9): A LOOP RUNS BUT A MESSAGE NEVER ARRIVES. Once an hour a real message goes from the self-test identity to the
hub's own receiver, through the send service everybody uses; the receiver finds it unread through the inbox service, marks it
read and answers, and the answer is read back. Proves: sent, stored, unread, read, answered.

Does NOT prove: that anybody can sign in or call the hub (the receiver has no token; the answer times of ops/measure.py ask the
door), that anybody is rung (a ring needs a session on a machine; wake_log has those), or that a Claude session answers.

The receiver is made by the hub when the setting is on: kind `system`, no token, so nobody can sign in as it; in no list or
picker. HUB_MESSAGE_PROBE: empty = off; "on" = it runs, and three misses in a week are only "would open"; "cards" = a card."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from pathlib import Path
from typing import Any

from hub import alive
from hub.agents.service import PROBE_ID as ECHO
from hub.auth.deps import AuthContext
from hub.console.dod import _data_dir
from hub.db.conn import Database
from hub.db.util import new_id, now
from hub.delivery.inbox import fetch_inbox
from hub.limits import get_limits
from hub.messages import service as messages
from hub.rooms.errors import HubError
from ops import incidents

log = logging.getLogger("hub.probe")

ASKER = "selftest"
EVERY_S = 3600.0
NOT_NOW = (423, 429)  # the hub is paused, or a budget is spent: nothing is wrong with messages


async def _who(db: Database, agent_id: str) -> AuthContext | None:
    r = await db.fetchone(
        "SELECT id, kind, trust_tier, lifecycle, scopes FROM agents WHERE id=? AND revoked_at IS NULL",
        (agent_id,),
    )
    if r is None:
        return None
    return AuthContext(r["id"], r["kind"], r["trust_tier"], r["lifecycle"], None, frozenset(json.loads(r["scopes"])), "probe")  # fmt: skip


async def _pass_on(db: Database, state: Any, sender: AuthContext, to: str, text: str) -> str:
    """One message, then read by the one it is for: "" when it arrived there unread, else what went wrong."""
    sent = await messages.send_dm(db, sender, to, text, limits=get_limits(state))
    await messages.notify_committed(state, db, sent, sender.agent_id)
    got = await fetch_inbox(db, to, since=None, room=sent["room_id"], mentions_only=False, limit=50)
    if not any(text in str(m.get("content", "")) for m in got):
        return f"sent to {to}, not among its unread messages"
    async with db.write() as c:
        await c.execute(
            "UPDATE members SET last_read_seq = MAX(last_read_seq, ?) WHERE agent_id=? AND room_id=?",
            (sent["seq"], to, sent["room_id"]),
        )
    if await fetch_inbox(db, to, since=None, room=sent["room_id"], mentions_only=False, limit=50):
        return f"read by {to}, still unread after"
    await _out_of_sight(db, sent["room_id"])
    return ""


async def _receiver(db: Database) -> AuthContext | None:
    """Made here when it is missing. An agent of that id that is not ours (another kind, or with a token) is left alone."""
    async with db.write() as c:
        await c.execute(
            "INSERT OR IGNORE INTO agents(id, display_name, kind, lifecycle, trust_tier, scopes, created_at)"
            " VALUES (?,'Hub test receiver','system','permanent','local',?,?)",
            (ECHO, json.dumps(["hub:read", "hub:send"]), now()),
        )
    got = await _who(db, ECHO)
    if got is None or got.kind != "system":
        return None
    if await db.fetchone("SELECT 1 FROM tokens WHERE agent_id=? AND revoked_at IS NULL", (ECHO,)):
        return None
    return got


async def _out_of_sight(db: Database, room_id: str) -> None:
    async with db.write() as c:  # as #selftest: kept, and not in the Chat list
        await c.execute(
            "UPDATE rooms SET console_state='archived', console_state_at=? WHERE id=? AND console_state != 'archived'",
            (now(), room_id),
        )


async def once(db: Database, state: Any) -> str | None:
    """One round. None: off, no self-test identity, or not now. "": there and back. Else what went wrong, also written down."""
    if state.settings.message_probe not in ("on", "cards"):
        return None
    asker = await _who(db, ASKER)
    if asker is None or (echo := await _receiver(db)) is None:
        return None
    mark = new_id()
    try:
        wrong = await _pass_on(db, state, asker, ECHO, f"message probe {mark}: asked")
        wrong = wrong or await _pass_on(db, state, echo, ASKER, f"message probe {mark}: answered")
    except HubError as e:
        if e.status_code in NOT_NOW:
            return None
        wrong = f"refused: {e.status_code}"
    except Exception as e:  # noqa: BLE001  that it broke is the finding
        wrong = f"it broke: {type(e).__name__}"
    if wrong:
        log.error("message probe: %s", wrong)
        run = _data_dir(state.settings) / "run"
        with contextlib.suppress(OSError):
            await asyncio.to_thread(incidents.add, str(Path(run)), "probe:message", "a test message did not go there and back", wrong, None, "probe")  # fmt: skip
    return wrong


async def loop(db: Database, state: Any, every_s: float = EVERY_S) -> None:
    while True:
        try:
            await once(db, state)
            alive.beat()
        except Exception:  # noqa: BLE001  the next pass tries again
            log.exception("the message probe failed")
        await asyncio.sleep(every_s)
