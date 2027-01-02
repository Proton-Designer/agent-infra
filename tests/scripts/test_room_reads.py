"""The page of numbers counts what the real inbox really handed out: made-up rooms, the real tools."""

from __future__ import annotations

import sqlite3
import sys

import pytest

from hub.delivery import admission
from hub.mcp import compact, handed
from scripts import room_reads
from tests.mcp.conftest import Env, parse, with_env

LONG = "the second index is not needed " * 30


async def call(s, tool: str, **kw):
    return parse(await s.call_tool(tool, kw))


@with_env
async def test_it_counts_what_the_inbox_gave_by_room_and_reader(env: Env):
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(compact, "FORMAT", "compact")
        mp.setattr(admission, "ON", True)
        handed._given.clear()
        for who in ("ann", "bob", "cat"):
            await env.agent(who)
        async with env.session("ann") as s:
            await call(s, "create_room", name="#sample", members=["bob", "cat"])
            await call(s, "send", room="#sample", text=LONG, mentions=["bob"])
            await call(s, "send", room="#sample", text=LONG)
            await call(s, "send", to_agent="bob", text=LONG)  # a DM is not in the page
        async with env.app.state.db.write() as c:
            await c.execute("UPDATE members SET notify='all' WHERE agent_id='bob'")
            await c.execute("UPDATE members SET notify='mentions' WHERE agent_id='cat'")
        async with env.session("bob") as s:
            inbox = await call(s, "read_inbox")
            answer = await call(s, "get_history", room="#sample")
        async with env.session("cat") as s:
            await call(s, "read_inbox")

    path = env.app.state.settings.db_path
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    [bob] = [r for r in room_reads.measure(db, "2000", True) if r["agent"] != "ann"]
    assert bob["agent"] == "bob" and (bob["for_n"], bob["other_n"]) == (1, 1)  # cat was given none
    got = [m for m in inbox["messages"] if "sample" in m.split("\n")[0]]
    assert len(got) == 2 and bob["for_chars"] + bob["other_chars"] == sum(map(len, got))
    assert bob["other_chars"] < 300 < len(LONG) < bob["other_whole"]
    assert bob["calls"] == 1 and bob["call_chars"] >= len(str(answer)) * 0.9

    text = room_reads.page(room_reads.measure(db, "2000", True), 7, True)
    team, groups = text.split("GROUP CHATS")
    assert "#sample" in groups and "#sample" not in team and "index" not in text


def test_it_only_reads_and_says_when_there_is_no_database(tmp_path, monkeypatch):
    missing = tmp_path / "hub.db"
    monkeypatch.setattr(sys, "argv", ["room_reads", "--db", str(missing), "--admission", "on"])
    with pytest.raises(SystemExit, match="no database"):
        room_reads.main()
    assert not missing.exists()
