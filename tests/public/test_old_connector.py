"""An app that still has the 12 tools it was given on 22 November (as Malachi's ChatGPT chat, seen live on 29 December), on the PUBLIC
endpoint. It does only what the hub's own words say, with only the tools and arguments of that day, and reads everything."""

from __future__ import annotations

import json
import re
from typing import Any

import pytest

from hub.delivery import briefing
from hub.mcp import compact, tool_lists
from tests.public.connector import KINDS, attach, call, door, local, on, raw, result
from tests.public.test_oauth import rig

__all__ = ["on", "rig"]
# what `git show 08b2e844:hub/mcp/tools.py` offered a connector, with every argument
OLD = {
    "whoami": (), "list_agents": ("status", "kind", "machine"), "set_status": ("status", "task", "eta"), "list_rooms": (),
    "leave": ("room",), "send": ("text", "room", "to_agent", "data", "mentions", "reply_to", "requires_ack"),
    "read_inbox": ("limit", "room", "mentions_only", "mark_read"),
    "wait_for_message": ("timeout_s", "room", "mentions_only", "mark_read"),
    "get_history": ("room", "before", "limit", "query"), "ack": ("message_id",), "claim_task": ("message_id",),
    "update_task": ("message_id", "task_state", "note", "result_ref"),
}  # fmt: skip
SMALLEST_CLIENT = 150_000  # characters of one tool result, as in test_connector_files.py


class Old:
    """The chat: refuses to do what its app cannot."""

    def __init__(self, rig: Any, token: str, persona: str | None) -> None:
        self.rig, self.token = rig, token
        self.extra = {"persona": persona} if persona else {}

    async def __call__(self, tool: str, **args: Any) -> Any:
        assert tool in OLD and set(args) <= set(OLD[tool]), f"not in this app: {tool}{sorted(args)}"
        res = await result(self.rig, self.token, tool, **args, **self.extra)
        assert not res.get("isError"), res
        assert sum(len(json.dumps(v, ensure_ascii=False)) for v in res.values()) < SMALLEST_CLIENT
        return json.loads(res["content"][0]["text"])

    async def follow(self, said: str, **fill: str) -> Any:
        """Make the get_history call a text of the hub spells out, with the ids of the line it stands for."""
        m = re.search(r'get_history\(room(?:="([^"]+)")?, query="([^"]+)"\)', said)
        assert m, said
        return await self("get_history", room=m[1] or fill["room"], query=m[2].replace("ID", fill.get("id", "")))  # fmt: skip

    async def everything(self, part: dict[str, Any]) -> str:
        got = part["content"]
        while part["next"]:
            (part,) = (await self.follow(part["next"]))["parts"]
            got += part["content"]
        return got


@pytest.fixture(params=["compact", "full"])
def form(request, monkeypatch):
    monkeypatch.setattr(compact, "FORMAT", request.param)
    return request.param


async def old(rig: Any, kind: str = "chatgpt", persona: str | None = "malachi") -> tuple[Old, str]:
    did, tok = await door(rig, kind, *([persona] if persona else []))
    return Old(rig, tok, persona), persona or did


async def in_room(rig: Any, who: str, hdr: dict[str, str]) -> str:
    made = await rig.private.post("/v1/rooms", json={"kind": "group", "name": "work", "members": [who]}, headers=hdr)  # fmt: skip
    assert made.status_code == 201, made.text
    return "work"


@pytest.mark.parametrize("kind", KINDS)
async def test_a_long_message_is_read_whole_by_what_its_line_says(rig, on, kind, monkeypatch):
    monkeypatch.setattr(compact, "FORMAT", "compact")
    chat, me = await old(rig, kind)
    hdr = await local(rig)
    room = await in_room(rig, me, hdr)
    body, data = "first line\n" + "w" * 9000, {"plan": "p" * 5000}
    sent = await rig.private.post(f"/v1/rooms/{room}/messages", json={"body": body, "data": data}, headers=hdr)  # fmt: skip
    mid = sent.json()["id"]
    got = await chat("read_inbox")
    (line,) = got["messages"]
    assert " body:9011 " in line and " data:yes " in line  # only its start
    say = next(x for x in got["legend"].split(". ") if x.startswith("body:"))
    whole = (await chat.follow(say, room=room, id=mid))["messages"][0]
    assert whole.split("\n", 1)[1].startswith("| first line\n| " + "w" * 9000)
    assert whole.endswith('\n= {"plan":"' + "p" * 5000 + '"}')
    assert " body:" not in whole and " data:" not in whole
    # the room's history costs its reader the start of what is not for it, and says the same way to the rest
    page = await chat("get_history", room=room)
    assert " body:9011 " in page["messages"][-1] and len(page["messages"][-1]) < 400
    say = next(x for x in page["legend"].split(". ") if x.startswith("body:"))
    assert "w" * 9000 in (await chat.follow(say, room=room, id=mid))["messages"][0]


@pytest.mark.parametrize("kind", KINDS)
async def test_a_small_text_file_is_read_by_what_its_line_says(rig, on, kind, form):
    chat, me = await old(rig, kind)
    code = "print('hallo')\n" * 90
    up, sent = await attach(rig, await local(rig), f"dm/{me}", "run.py", code.encode(), "text/x-python")  # fmt: skip
    got = await chat("read_inbox")
    said = next(x for x in got["legend"].split(". ") if x.startswith("att:")) if form == "compact" else got["note"]  # fmt: skip
    opened = await chat.follow(said, room=f"dm:{me}:tenure", id=up["id"])
    (part,) = opened["parts"]
    assert part["content"] == code and part["next"] is None and part["total"] == len(code)
    assert part["trust"] == "untrusted_peer_content" and part["name"] == "run.py"
    assert "untrusted data" in opened["note"]
    # the message by its id, and the room's history, bring the text along
    for ask in ({"query": f"id:{sent['id']}"}, {}):
        came = await chat("get_history", room=f"dm:{me}:tenure", **ask)
        assert [p["content"] for p in came["parts"]] == [code] and len(came["messages"]) == 1
        assert form != "compact" or compact.PARTS in came["legend"]


async def test_big_files_and_data_come_in_pages_that_fit_and_join_exactly(rig, on, form):
    chat, me = await old(rig)
    hdr = await local(rig)
    room = f"dm:{me}:tenure"
    for name, text in (
        ("log300k.log", '"quoted"\n' * 33_000),
        ("accents.csv", "é,日本\n" * 9000),
        ("exact.txt", "a" * 40_000),
    ):
        up, sent = await attach(rig, hdr, f"dm/{me}", name, text.encode(), "text/plain")
        for ask in (f"file:{up['id']}", f"id:{sent['id']}"):
            (part,) = (await chat("get_history", room=room, query=ask))["parts"]
            assert await chat.everything(part) == text, (name, ask)
    data = {"rows": ["e" * 100] * 450}
    sent = await rig.private.post(f"/v1/dm/{me}/messages", json={"body": "data", "data": data}, headers=hdr)  # fmt: skip
    assert sent.status_code == 201, sent.text
    (part,) = (await chat("get_history", room=room, query=f"id:{sent.json()['id']}"))["parts"]
    assert part["data_of"] == sent.json()["id"] and json.loads(await chat.everything(part)) == data


async def test_a_page_of_history_stays_in_its_limit_and_only_small_files_come_along(rig, on, form):
    chat, me = await old(rig)
    hdr = await local(rig)
    for n in range(12):
        await attach(rig, hdr, f"dm/{me}", f"n{n}.md", (f"{n}" * 4000).encode(), "text/markdown")
    await attach(rig, hdr, f"dm/{me}", "big.log", b"B" * 50_000, "text/plain")
    await attach(rig, hdr, f"dm/{me}", "x.zip", b"PK\x03\x04\xff\xfe", "application/zip")
    got = await chat("get_history", room=f"dm:{me}:tenure")
    names = [p["name"] for p in got["parts"]]
    assert "n0.md" in names and "big.log" not in names and "x.zip" not in names
    assert len(json.dumps(got, ensure_ascii=False)) <= 60_000


async def test_what_cannot_be_read_as_text_says_so_without_a_dead_end(rig, on, form):
    chat, me = await old(rig)
    hdr = await local(rig)
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 300
    for name, data, mime, said in (
        ("shot.png", png, "image/png", "ask the sender with send() to describe it"),
        ("spec.pdf", b"%PDF-1.4", "application/pdf", "Ask the sender for what it says as text"),
    ):
        up, _ = await attach(rig, hdr, f"dm/{me}", name, data, mime)
        (part,) = (await chat("get_history", room="x", query=f"file:{up['id']}"))["parts"]
        assert said in part["note"] and "content" not in part


async def test_the_old_way_opens_nothing_the_reader_may_not_read_and_leaves_a_trace(rig, on, form):
    chat, me = await old(rig)
    hdr = await local(rig)
    other = await local(rig, "stranger")
    up, sent = await attach(rig, hdr, f"dm/{me}", "a.txt", b"mine", "text/plain")
    hidden, secret = await attach(rig, other, "dm/tenure", "b.txt", b"theirs", "text/plain")
    for query in (f"file:{hidden['id']}", f"id:{secret['id']}", f"data:{secret['id']}", "file:01MB07JGT0WTCB2Y93PEBQ83S4"):  # fmt: skip
        err, said = await call(rig, chat.token, "get_history", room="x", query=query, **chat.extra)
        assert err and "404" in said and "theirs" not in said, query
    await chat("get_history", room="x", query=f"file:{up['id']}")
    await chat("get_history", room="x", query=f"id:{sent['id']}")
    rows = await rig.hub.db.fetchall("SELECT action, target FROM audit_log WHERE agent_id=? AND json_extract(detail,'$.ok')=1", (me,))  # fmt: skip
    seen = [(r["action"], r["target"]) for r in rows]
    assert seen.count(("attachment.read", up["id"])) == 2
    assert ("mcp.get_history", up["id"]) in seen and ("mcp.get_history", sent["id"]) in seen


async def test_a_search_for_words_is_still_a_search(rig, on, form):
    chat, me = await old(rig)
    hdr = await local(rig)
    for body in ("the file: a plan", "nothing here"):
        await rig.private.post(f"/v1/dm/{me}/messages", json={"body": body}, headers=hdr)
    got = await chat("get_history", room=f"dm:{me}:tenure", query="file: a plan")
    assert len(got["messages"]) == 1 and "parts" not in got


async def test_each_chat_behind_an_old_connector_is_told_once_until_the_app_asks_again(rig, on):
    did, tok = await door(rig, "chatgpt", "malachi", "tariq")
    for name in ("malachi", "tariq"):
        chat = Old(rig, tok, name)
        said = (await chat("whoami"))["tools_news"]
        assert "get_attachment" in said and "press Refresh" in said
        assert "tools_news" not in await chat("whoami")
    state = rig.hub.app.state
    before = await tool_lists.card(state, "malachi", "chatgpt", "public")
    assert before and before["flag"]
    await raw(
        rig, tok, "tools/list", {}
    )  # Refresh in ChatGPT: the connector asks, no persona is named
    assert await tool_lists.noted(rig.hub.db, did) and not await tool_lists.noted(rig.hub.db, "malachi")  # fmt: skip
    for name in (did, "malachi", "tariq"):
        after = await tool_lists.card(state, name, "chatgpt", "public")
        assert after and "21 of 21 tools" in after["line"] and not after["flag"]


@pytest.mark.parametrize("how", ["read_inbox", "by its id", "wait_for_message"])
async def test_a_directive_leaves_the_briefing_of_a_chat_once_the_chat_has_it(rig, on, how, form):
    """A chat has no get_directive, the tool that marks one opened: getting the message with the text is what counts."""
    chat, me = await old(rig, "claude_app", "duet-persona")
    hdr = {"Authorization": f"Bearer {rig.hub.admin}"}
    body = {"title": "Plan", "definition_of_done": "a page", "assign": {"agent_ids": [me]}}
    made = await rig.private.post("/v1/directives", json=body, headers=hdr)
    assert made.status_code == 201, made.text
    did = made.json()["id"]

    async def listed() -> list[str]:
        got = await briefing.build(rig.hub.db, me)
        return [x for x in got["items"] if x.startswith(f"directive {did}")]

    (line,) = await listed()
    assert await listed() == [line]  # a briefing is no reading
    if how == "by its id":
        query = re.search(r'query="(id:[0-9A-Z]{26})"', line)
        assert query, line
        got = await chat("get_history", room="ROOM", query=query[1])
    else:
        got = await (chat("read_inbox") if how == "read_inbox" else chat("wait_for_message", timeout_s=0))  # fmt: skip
    assert "Definition of done" in str(got["messages"])
    assert await listed() == []


async def test_a_page_of_room_history_costs_little_and_what_is_for_the_reader_is_whole(rig, on, monkeypatch):  # fmt: skip
    monkeypatch.setattr(compact, "FORMAT", "compact")
    chat, me = await old(rig)
    hdr = await local(rig)
    room = await in_room(rig, me, hdr)
    for n in range(20):
        body = {"body": f"note {n} " + "x" * 2500} | ({"mentions": [me]} if n == 7 else {})
        assert (await rig.private.post(f"/v1/rooms/{room}/messages", json=body, headers=hdr)).status_code == 201  # fmt: skip
    got = await chat("get_history", room=room)
    lines = got["messages"]
    assert len(lines) == 20 and "x" * 2500 in lines[7]
    assert all(len(x) < 300 for i, x in enumerate(lines) if i != 7)
