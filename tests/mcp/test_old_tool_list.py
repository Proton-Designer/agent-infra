"""An app may keep the tool list of the day it was connected. What an agent must be able to do then still works (the reading itself:
tests/public/test_old_connector.py), no text sends it to a tool it may lack without a way it has, and the hub notes who has which list.
"""

from __future__ import annotations

import ast
import json
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hub.console import timefmt
from hub.mcp import board_tools, compact, core_tools, output, tool_lists, tools
from hub.mcp.hub import McpHub
from tests.mcp.conftest import Env, open_env, parse, with_env

HUB = McpHub()
CONNECTORS = {"chatgpt": HUB.reduced, "claude_app": HUB.claude, "gemini": HUB.gemini}
ROOT = Path(__file__).parents[2]
# Texts only a session on the hub's own machines gets. It fetches the list at every start, so no way for old lists is needed.
LOCAL_ONLY = {
    "hub/delivery/inbox.py": "[already pushed into your session: ",  # only the plugin's hooks report what a session displayed
}


def younger() -> set[str]:
    """What a connector is offered beyond the first tools: read from the registry, so a new tool is in it by itself."""
    public = {n for n, s in tools.REGISTRY.items() if s.public}
    public |= set(board_tools.FACTS)  # offered when that part is on
    return public - core_tools.CORE


def dead_ends(text: str) -> list[str]:
    """The sentences that send a reader to a younger tool and name no way with a first one. `name(` for a plain word."""
    out = []
    for said in re.split(r"(?<=\.)\s+|\n", text):
        named = {n for n in younger() if re.search(rf"\b{n}\b" if "_" in n else rf"\b{n}\(", said)}
        if named and not any(re.search(rf"\b{c}\b", said) for c in core_tools.CORE):
            out.append(said)
    return out


def test_the_first_tools_are_fixed():
    """The set of 22 November, by name: adding to it would promise a tool that older connectors do not have."""
    assert sorted(core_tools.CORE) == [
        "ack", "claim_task", "get_history", "leave", "list_agents", "list_rooms", "read_inbox", "send", "set_status",
        "update_task", "wait_for_message", "whoami",
    ]  # fmt: skip
    for name, server in CONNECTORS.items():
        assert {t.name for t in server._tool_manager.list_tools()} >= core_tools.CORE, name


@pytest.mark.guard
@pytest.mark.parametrize("app", CONNECTORS)
def test_no_first_tool_and_no_legend_sends_a_reader_only_to_a_younger_tool(app):
    told = [*compact.MARKERS.values(), compact.PARTS, compact.LEGEND, compact.RULE, tools.FILE_NOTE]
    told.append(CONNECTORS[app].instructions or "")
    for t in CONNECTORS[app]._tool_manager.list_tools():
        if t.name in core_tools.CORE:
            told.append(t.description)
            told += [p.get("description", "") for p in t.parameters["properties"].values()]
    assert [d for text in told for d in dead_ends(text)] == []


def _strings(path: Path):
    """The strings a module can say to somebody: not its docstrings or SQL, and not the description of a younger tool (who reads that
    has the tool). An f-string is one text."""
    tree = ast.parse(path.read_text())
    skip: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            skip.add(id(node.value))
        if isinstance(node, ast.AsyncFunctionDef) and node.name not in core_tools.CORE:
            for deco in node.decorator_list:
                if isinstance(deco, ast.Call) and getattr(deco.func, "id", "") == "tool":
                    skip.update(id(n) for part in (deco, node.args) for n in ast.walk(part))
        if isinstance(node, ast.JoinedStr):
            skip.update(id(n) for n in ast.walk(node) if n is not node)
    for node in ast.walk(tree):
        if id(node) in skip:
            continue
        if isinstance(node, ast.JoinedStr):
            yield "".join(
                str(v.value) if isinstance(v, ast.Constant)
                else "get_history(" if "opens(" in ast.unparse(v)  # core_tools.opens writes that call
                else "X"
                for v in node.values
            )  # fmt: skip
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.value


def _sources():
    for path in sorted((ROOT / "hub").rglob("*.py")):
        where = path.relative_to(ROOT).as_posix()
        if not where.startswith(
            ("hub/console/", "hub/dashboard/", "hub/cli")
        ):  # those are read by Ayman
            yield where, path


@pytest.mark.guard
def test_no_text_anywhere_in_the_hub_sends_an_agent_only_to_a_younger_tool():
    found = [
        (where, d)
        for where, path in _sources()
        for text in _strings(path)
        if re.search(r"[ (]", text)
        and not re.match(r"\s*(SELECT|INSERT|UPDATE) ", text)
        and not text.startswith(LOCAL_ONLY.get(where, "\0"))
        for d in dead_ends(text)
    ]
    assert found == []


def test_a_tool_of_tomorrow_is_held_to_the_same(monkeypatch):
    spec = tools.REGISTRY["get_message"]
    monkeypatch.setitem(tools.REGISTRY, "open_drawing", spec)
    assert dead_ends("dwg: = a drawing: open_drawing(ID) shows it") == [
        "dwg: = a drawing: open_drawing(ID) shows it"
    ]
    assert not dead_ends('open_drawing(ID) shows it, get_history(room, query="file:ID") too')
    monkeypatch.setitem(compact.MARKERS, "dwg:", "dwg: = a drawing: open_drawing(ID) shows it")
    with pytest.raises(AssertionError):
        test_no_first_tool_and_no_legend_sends_a_reader_only_to_a_younger_tool("chatgpt")


@pytest.mark.parametrize("app", CONNECTORS)
def test_the_way_with_old_tools_needs_no_argument_that_is_younger_than_they_are(app):
    """get_history(room, before, limit, query) is the signature of 22 November."""
    (t,) = [t for t in CONNECTORS[app]._tool_manager.list_tools() if t.name == "get_history"]
    assert {"room", "before", "limit", "query"} <= set(t.parameters["properties"])
    call = core_tools.opens("file", "01MB07JGT0WTCB2Y93PEBQ83S4", 'dm:a:b" x', 40000)
    assert call == 'get_history(room="dm:a:b-x", query="file:01MB07JGT0WTCB2Y93PEBQ83S4@40000")'
    assert core_tools.ref("file:01MB07JGT0WTCB2Y93PEBQ83S4@40000") == ("file", "01MB07JGT0WTCB2Y93PEBQ83S4", 40000)  # fmt: skip
    for words in (None, "", "file: the plan", "id:short", "see file:01MB07JGT0WTCB2Y93PEBQ83S4"):
        assert core_tools.ref(words) is None


# ---- which list an app has -------------------------------------------------------------------------------
async def older(env: Env, connector: str, *lacks: str) -> None:
    """The hub gained these tools after this connector last asked."""
    row = await env.app.state.db.fetchone("SELECT value FROM hub_state WHERE key=?", (tool_lists.LIST + connector,))  # fmt: skip
    had = json.loads(row["value"])
    had["names"] = [n for n in had["names"] if n not in lacks]
    async with env.app.state.db.write() as c:
        await c.execute(
            "UPDATE hub_state SET value=?, updated_at='2026-11-24T10:00:00.000Z' WHERE key=?",
            (json.dumps({**had, "hash": "old"}), tool_lists.LIST + connector),
        )


async def rows(env: Env, prefix: str) -> dict[str, tuple[str, str]]:
    got = await env.app.state.db.fetchall(
        "SELECT key, value, updated_at FROM hub_state WHERE key LIKE ?", (prefix.replace("_", "%") + "%",)
    )  # fmt: skip
    return {r["key"].removeprefix(prefix): (r["value"], r["updated_at"]) for r in got}


@with_env
async def test_the_hub_notes_when_each_connector_asked_and_what_it_was_given(env: Env):
    await env.agent("gpt", "chatgpt", "public")
    await env.agent("dev")
    async with env.session("gpt") as s:
        assert "gpt" not in await rows(env, tool_lists.LIST)  # connected, not asked yet
        listed = {t.name for t in (await s.list_tools()).tools}
    async with env.session("dev") as s:
        await s.list_tools()
    noted = await rows(env, tool_lists.LIST)
    assert set(noted) == {"gpt", "dev"}
    assert set(json.loads(noted["gpt"][0])["names"]) == listed
    assert json.loads(noted["gpt"][0])["hash"] == (await HUB.offer("chatgpt", "public")).hash
    # an app that asks at every session: the same answer is not written again and again, a different one at once
    async with env.session("gpt") as s:
        await s.list_tools()
        assert (await rows(env, tool_lists.LIST))["gpt"] == noted["gpt"]
        await older(env, "gpt", "react")
        await s.list_tools()
    assert "react" in json.loads((await rows(env, tool_lists.LIST))["gpt"][0])["names"]


@with_env
async def test_the_notes_of_ended_sessions_do_not_pile_up(env: Env):
    for name in ("one", "two"):
        await env.agent(name)
        async with env.session(name) as s:
            await s.list_tools()
        if name == "one":
            async with env.app.state.db.write() as c:
                await c.execute("UPDATE agents SET revoked_at='2026-12-01T00:00:00.000Z' WHERE id='one'")  # fmt: skip
    assert set(await rows(env, tool_lists.LIST)) == {"two"}


@with_env
async def test_an_agent_is_told_once_which_tools_are_new_and_how_its_app_gets_them(env: Env):
    await env.agent("gpt", "chatgpt", "public")
    async with env.session("gpt") as s:
        await s.list_tools()
        assert "tools_news" not in parse(await s.call_tool("whoami", {}))  # it has them all
        await older(env, "gpt", "react", "get_message")
        said = parse(await s.call_tool("whoami", {}))["tools_news"]
        assert "(2026-11-24): get_message, react." in said
        assert "press Refresh" in said and "get_history(room, query=" in said
        for again in ("whoami", "briefing"):
            assert "tools_news" not in parse(await s.call_tool(again, {}))
        await older(env, "gpt", "whois")  # one more since
        assert "whois" in parse(await s.call_tool("briefing", {}))["tools_news"]


@with_env
async def test_an_app_never_seen_to_ask_may_have_the_first_list_and_a_local_session_is_left_alone(env: Env):  # fmt: skip
    await env.agent("gpt", "chatgpt", "public")
    await env.agent("claude", "claude_app", "public")
    await env.agent("dev")
    for who, how in (("gpt", "press Refresh"), ("claude", "by itself")):
        async with env.session(who) as s:
            said = parse(await s.call_tool("whoami", {}))["tools_news"]
        assert how in said and all(n in said for n in ("get_attachment", "get_message", "whois"))
        assert "may lack" in said
    async with env.session("dev") as s:
        assert "tools_news" not in parse(await s.call_tool("whoami", {}))


@with_env
async def test_his_page_says_which_list_an_app_has_and_pushes_nothing(env: Env):
    state = env.app.state
    for name, kind in (("gpt", "chatgpt"), ("claude", "claude_app"), ("gem", "gemini")):
        await env.agent(name, kind, "public")

    async def card(name: str, kind: str):
        return await tool_lists.card(state, name, kind, "public")

    # never asked since the hub notes it: said, and only ChatGPT is known to keep its first list
    first = await card("gpt", "chatgpt")
    assert first and first["flag"] and "refresh the connector in ChatGPT" in first["line"]
    for name, kind in (("claude", "claude_app"), ("gem", "gemini")):
        other = await card(name, kind)
        assert other and not other["flag"] and "not fetched" in other["line"]
    for name in ("gpt", "claude", "gem"):
        async with env.session(name) as s:
            await s.list_tools()
    n = len((await HUB.offer("chatgpt", "public")).names)
    full = await card("gpt", "chatgpt")
    assert full and full["line"].endswith(f"{n} of {n} tools") and not full["flag"] + full["how"]
    before = await state.db.fetchone("SELECT COUNT(*) AS n FROM messages")
    for name in ("gpt", "claude", "gem"):
        await older(env, name, "react", "get_message")
    with pytest.MonkeyPatch.context() as mp:  # the same year: an earlier one is shown with it
        mp.setattr(timefmt, "now", lambda: datetime(2026, 11, 28, 12, tzinfo=UTC))
        old = await card("gpt", "chatgpt")
    assert old and re.fullmatch(
        rf"tool list from Nov 24, \d+:\d\d [AP]M CT, {n - 2} of {n} tools: refresh the connector in ChatGPT",
        old["line"],
    )
    assert old["flag"] and "chatgpt.com/plugins" in old["how"]
    gem, claude = await card("gem", "gemini"), await card("claude", "claude_app")
    assert gem and gem["flag"] and claude and not claude["flag"]  # Claude asks again by itself
    assert await tool_lists.card(state, "ayman", "human", "owner") is None
    after = await state.db.fetchone("SELECT COUNT(*) AS n FROM messages")
    assert after["n"] == before["n"]


# ---- what an answer may cost, and what is a search -------------------------------------------------------
@pytest.mark.parametrize("line", ["- ok\n", "日本語\n", '"q"\n', "word word word\n"])
async def test_an_answer_keeps_its_limit_whatever_the_messages_are_made_of(tmp_path, line):
    """Bodies are quoted line by line, which makes many short lines longer than they were: the limit is the answer's."""
    async with open_env(tmp_path) as env:
        await limit_holds(env, line)


async def limit_holds(env: Env, line: str) -> None:
    await env.agent("bob")
    await env.agent("ann")
    body = (line * 9000).encode()[:16000].decode(errors="ignore")
    async with env.session("bob") as s:
        for _ in range(9):
            res = await s.call_tool("send", {"to_agent": "ann", "text": body})
            assert not res.is_error, res
    compact.FORMAT, before = "compact", compact.FORMAT
    try:
        async with env.session("ann") as s:
            seen: list[int] = []
            ask: dict = {"room": "dm:ann:bob"}
            while ask:
                got = parse(await s.call_tool("get_history", ask))
                assert len(json.dumps(got, ensure_ascii=False)) <= output.MAX_OUTPUT_CHARS
                assert tools._sent_bytes(got) <= tools.SENT_MAX
                seen += reversed([int(re.match(r"#(\d+)", m)[1]) for m in got["messages"]])  # type: ignore[index]
                ask = {**ask, "before": got["next_before"]} if got["next_before"] else {}
            assert seen == sorted(seen, reverse=True) and len(seen) == 9  # each once, none left out
            read = []
            while got := parse(await s.call_tool("read_inbox", {})):
                assert len(json.dumps(got, ensure_ascii=False)) <= output.MAX_OUTPUT_CHARS
                read += [int(re.match(r"#(\d+)", m)[1]) for m in got["messages"]]  # type: ignore[index]
                if not got["more"]:
                    break
            assert read == sorted(seen)  # what did not fit was not marked read
    finally:
        compact.FORMAT = before


def test_words_that_only_look_like_an_id_are_searched_for():
    for words in ("file:requirements", "data:warehouse2025", "id:0123456789", "id:mailchimp-key"):
        assert core_tools.ref(words) is None
    assert core_tools.ref("id:01MB07JGT0WTCB2Y93PEBQ83S4")
