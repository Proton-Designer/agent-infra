"""get_history leaves out, once, the text of what this connection was given whole in the last 15 minutes, and of nothing else."""

from __future__ import annotations

import json

import httpx2
import pytest
from typer.testing import CliRunner

from hub.cli import app
from hub.config import Settings
from hub.mcp import compact, handed
from tests.mcp.conftest import Env, parse, with_env

LONG = "the third index is needed after all " * 20
ROOM = "#sample"


@pytest.fixture(autouse=True)
def a_compact_hub_and_a_clock(monkeypatch):
    monkeypatch.setattr(compact, "FORMAT", "compact")
    handed._given.clear()
    handed._left.clear()
    clock = {"t": 1000.0}
    monkeypatch.setattr(handed, "clock", lambda: clock["t"])
    HANDS.update(clock=clock)
    yield
    handed._given.clear()


HANDS: dict = {}


async def call(s, tool: str, **kw):
    return parse(await s.call_tool(tool, kw))


async def sample(env: Env, *bodies: str) -> None:
    await env.agent("ann")
    await env.agent("bob")
    async with env.session("ann") as s:
        await call(s, "create_room", name=ROOM, members=["bob"])
        for text in bodies:
            await call(s, "send", room=ROOM, text=text)


@with_env
async def test_a_page_asked_for_again_is_headers_and_each_message_is_whole_by_its_id(env: Env):
    await sample(env, LONG, LONG + "2", "ok")
    async with env.session("bob") as s:
        first = await call(s, "get_history", room=ROOM)
        assert (
            all(compact.is_whole(m) for m in first["messages"]) and "given" not in first["legend"]
        )
        HANDS["clock"]["t"] += 4 * 60
        again = await call(s, "get_history", room=ROOM)
        *long, ok = again["messages"]
        assert ok.endswith("\n| ok")  # two words cost less than the mark
        for line, was in zip(long, first["messages"], strict=False):
            assert "\n" not in line and " given:4m id:" in line
            assert line.split(" given:")[0] == was.split(" id:")[0]
            id = line.rsplit("id:", 1)[1]
            assert (await call(s, "get_message", message_id=id))["message"]["content"].startswith(LONG.strip())  # fmt: skip
            whole = await call(s, "get_history", room=ROOM, query=f"id:{id}")
            assert LONG.strip() in whole["messages"][0]
        assert "given:Nm = you were given this whole" in again["legend"]
        assert len(str(again)) < len(str(first)) * 0.7


@with_env
async def test_it_is_left_out_once_so_who_lost_it_has_it_by_asking_again(env: Env):
    """A compacted chat, a subagent on the same token, an answer that never arrived: the hub sees none of them."""
    await sample(env, LONG, LONG + "2")
    async with env.session("bob") as s:
        pages = [(await call(s, "get_history", room=ROOM))["messages"] for _ in range(4)]
    assert [[" given:" in m for m in p] for p in pages] == [[False] * 2, [True] * 2] * 2


@with_env
async def test_a_search_shows_the_words_it_found(env: Env):
    await sample(env, LONG, LONG + "2")
    async with env.session("bob") as s:
        await call(s, "get_history", room=ROOM)
        found = (await call(s, "get_history", room=ROOM, query="index"))["messages"]
        assert len(found) == 2 and all("index" in m and "given:" not in m for m in found)


@with_env
async def test_the_briefs_of_the_hooks_start_anew_and_the_one_before_a_compaction_does_not(env: Env):  # fmt: skip
    await sample(env, LONG)
    agent = "/v1/agents/me"
    calls = {f"{agent}/pipeline-brief": False, f"{agent}/handoff-brief": False, f"{agent}/handoff-brief?ids_only=true": True}  # fmt: skip
    web = httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=env.app), base_url="http://127.0.0.1:8700", headers={"authorization": f"Bearer {env.tokens['bob']}"},
    )  # fmt: skip
    async with env.session("bob") as s, web as rest:
        for path, short in calls.items():
            await call(s, "whoami")
            await call(s, "get_history", room=ROOM)
            assert (await rest.get(path)).status_code == 200
            line = (await call(s, "get_history", room=ROOM))["messages"][0]
            assert ("given:" in line) is short, path
    # a program asks for envelopes: nothing is left out
    async with env.session("bob", extra={compact.FORMAT_HEADER: "full"}) as s:
        full = await call(s, "get_history", room=ROOM)
        assert [m["content"] for m in full["messages"]][:1] == [LONG]


@with_env
async def test_what_the_inbox_gave_counts_and_a_new_message_is_whole(env: Env):
    await sample(env, LONG)
    async with env.session("bob") as s:
        got = await call(s, "read_inbox")
        assert LONG.strip() in got["messages"][0]
        async with env.session("ann") as a:
            await call(a, "send", room=ROOM, text=LONG + "new")
        old, new = (await call(s, "get_history", room=ROOM))["messages"]
        assert " given:0m " in old and new.rstrip().endswith("new")


@with_env
async def test_after_fifteen_minutes_or_a_new_start_it_is_whole_again(env: Env):
    await sample(env, LONG)
    async with env.session("bob") as s:

        async def short() -> bool:
            return "given:" in (await call(s, "get_history", room=ROOM))["messages"][0]

        assert [await short(), await short()] == [False, True]
        assert not await short()
        HANDS["clock"]["t"] += handed.FOR_S
        assert [await short(), await short()] == [False, True]
        for start in ("whoami", "briefing"):
            assert not await short(), start
            await call(s, start)
            assert [await short(), await short()] == [False, True], start
    other = handed._given.copy()
    async with env.session("ann") as s:  # another agent has its own record
        assert "given:" not in (await call(s, "get_history", room=ROOM))["messages"][0]
    assert set(other) < set(handed._given)


@with_env
async def test_only_what_it_saw_whole_and_unchanged_is_shortened(env: Env):
    cut = "y" * 3000
    await sample(env, cut, LONG)
    async with env.session("bob") as s:
        for _ in range(2):  # only its start was shown: it stays as it is
            lines = (await call(s, "get_history", room=ROOM))["messages"]
            assert " body:3000 " in lines[0] and "given:" not in lines[0]
        async with env.app.state.db.write() as c:
            await c.execute("UPDATE messages SET body=body||' not so' WHERE body LIKE 'the third%'")
        assert "not so" in (await call(s, "get_history", room=ROOM))["messages"][1]


@with_env
async def test_aymans_words_are_never_shortened(env: Env):
    await sample(env)
    async with env.app.state.db.write() as c:
        await c.execute("INSERT OR IGNORE INTO agents(id, kind, lifecycle, trust_tier, created_at) VALUES ('ayman','human','permanent','owner','2025-01-01')")  # fmt: skip
        room = (await env.app.state.db.fetchone("SELECT id FROM rooms WHERE name=?", (ROOM,)))["id"]
        await c.execute(
            "INSERT INTO messages(id, room_id, sender_id, kind, body, created_at) VALUES (?,?,'ayman','text',?,?)",
            ("01MB07JGT0WTCB2Y93PEBQ83S4", room, LONG, "2099-01-01T00:00:00.000Z"),
        )
    async with env.session("bob") as s:
        for _ in range(2):
            line = (await call(s, "get_history", room=ROOM))["messages"][-1]
            assert line.split()[1] == "O" and LONG.strip() in line


@with_env
async def test_chats_behind_one_shared_connector_never_get_each_others_headers(env: Env):
    await sample(env, LONG)
    await env.agent("door", kind="claude_app", tier="external")
    async with env.app.state.db.write() as c:
        await c.execute("INSERT INTO members(room_id, agent_id, joined_at) SELECT id,'door','2026-01-01' FROM rooms WHERE name=?", (ROOM,))  # fmt: skip
    async with env.session("door") as s:
        for _ in range(2):
            got = await call(s, "get_history", room=ROOM)
            assert LONG.strip() in got["messages"][0]


def test_the_record_holds_no_text_and_stays_small(monkeypatch):
    env = {"id": "M", "content": LONG, "data": {"k": LONG}}
    monkeypatch.setattr(handed, "_key", lambda ctx: ctx)
    for k in range(handed.MAX_CONNECTIONS + 5):
        handed.gave(("t", str(k)), [env])
    handed.gave(("t", "x"), [{**env, "id": str(k)} for k in range(handed.MAX_IDS + 5)])
    assert len(handed._given) == handed.MAX_CONNECTIONS
    assert len(handed._given["t", "x"]) == handed.MAX_IDS and "index" not in str(handed._given)


@with_env
async def test_switched_off_every_page_is_whole_and_nothing_is_remembered(env: Env):
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("HUB_HISTORY_ONCE", "0")
        assert Settings().history_once is False
    assert env.app.state.settings.history_once is True  # on unless set off
    await sample(env, LONG, LONG + "2")
    async with env.session("bob") as s:
        await call(s, "get_history", room=ROOM)
        assert handed._given  # on: it does remember
        handed._given.clear()
        env.app.state.settings.history_once = False
        pages = [(await call(s, "get_history", room=ROOM))["messages"] for _ in range(2)]
        assert pages[0] == pages[1] and all(compact.is_whole(m) for m in pages[1])
        assert not handed._given


async def numbers(env: Env) -> dict[str, list[int]]:
    rows = await handed.report(env.app.state.db)
    return {r["agent"]: [r["left_out"], r["chars_saved"], r["again"], r["asked"]] for r in rows}


@with_env
async def test_what_is_left_out_is_counted_and_what_is_fetched_again_soon(env: Env):
    await sample(env, LONG, LONG + "2", LONG + "3")
    async with env.session("bob") as s:
        await call(s, "get_history", room=ROOM)
        assert await numbers(env) == {}
        pages = (await call(s, "get_history", room=ROOM))["messages"]
        saved = (await numbers(env))["bob"][1]
        assert abs(saved - 3 * len(LONG)) < 10  # the three texts, and nothing of the headers
        assert await numbers(env) == {"bob": [3, saved, 0, 0]}
        ids = [line.rsplit("id:", 1)[1] for line in pages]
        HANDS["clock"]["t"] += 60
        await call(s, "get_message", message_id=ids[0])
        await call(s, "get_message", message_id=ids[0])  # once for each that was left out
        await call(s, "get_history", room=ROOM, query=f"id:{ids[1]}")
        assert await numbers(env) == {"bob": [3, saved, 2, 2]}
        HANDS["clock"]["t"] += handed.AGAIN_S
        await call(s, "get_message", message_id=ids[2])  # later than 5 minutes
        assert await numbers(env) == {"bob": [3, saved, 2, 2]}
    stored = json.dumps([dict(r) for r in await env.app.state.db.fetchall("SELECT * FROM hub_state WHERE key GLOB 'history-once:*'")])  # fmt: skip
    assert "third index" not in stored and not any(i in stored for i in ids)


@with_env
async def test_the_next_page_counts_as_again_but_not_as_asked_and_a_new_start_as_neither(env: Env):  # fmt: skip
    await sample(env, LONG)
    async with env.session("bob") as s:
        for _ in range(3):  # whole, left out, whole
            await call(s, "get_history", room=ROOM)
        assert (await numbers(env))["bob"][0::2] == [1, 1] and (await numbers(env))["bob"][3] == 0
        await call(s, "get_history", room=ROOM)  # left out again
        await call(s, "whoami")
        await call(s, "get_history", room=ROOM)
        assert (await numbers(env))["bob"][0::2] == [2, 1]


def test_the_command_prints_the_days(tmp_path):
    db = str(tmp_path / "hub.db")
    got = CliRunner().invoke(app, ["stats", "history-once", "--db", db])
    assert got.exit_code == 0 and "nothing was left out in the last 7 days" in got.output, (
        got.output
    )
