"""FEED-TWO-ROWS: the browser tests fill one member's thread and open the seeded team's page. Which thread that page opens must
not depend on the clock. Seen on 1 Jan 2027 in a make check: the feed drew 2 rows (a day line and the one message of the other
member's thread) and nothing more, because the two members were stored a millisecond apart."""

from __future__ import annotations

import shutil
import sqlite3
import tempfile
from pathlib import Path

import pytest

from hub.console import team_messages
from hub.db.conn import Database
from hub.teams import service
from tests.console.test_chat_follow import qa


@pytest.mark.asyncio
@pytest.mark.parametrize("later", ["cc-macbook-dev", "cc-mini-dev"])
async def test_the_seeded_team_opens_the_same_thread_whenever_each_member_was_stored(later):
    tmp = Path(tempfile.mkdtemp(prefix="seed-order-")).resolve()  # noqa: ASYNC240
    hub = db = None
    try:
        path = tmp / "hub.db"
        owner = qa.hub_cli(tmp, path, "init")
        tokens = {a: qa.hub_cli(tmp, path, "agent", "create", a, "--kind", k, "--tier", t, *(["--machine", m] if m else [])) for a, k, t, m in qa.AGENTS}  # fmt: skip
        hub, port = qa.start_hub_free(tmp, path)
        qa.seed(f"http://127.0.0.1:{port}", path, owner, tokens)
        with sqlite3.connect(path) as tick:  # the clock moved between the two inserts
            tick.execute("UPDATE team_members SET added_at='2099-01-01T00:00:00.000Z' WHERE agent_id=?", (later,))  # fmt: skip
        db = await Database.open(str(path))
        members = await service._members(db, "qa-team")  # noqa: SLF001  the order the page gets
        assert team_messages.pick({"members": members}, "") == ("dm", "cc-macbook-dev")
    finally:
        if db is not None:
            await db.close()
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)
