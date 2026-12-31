"""TASK-230: FULL / LITE / MUTE per recipient, behind HUB_ADMISSION; off = exactly as before."""

from __future__ import annotations

from hub.delivery import admission
from hub.delivery.inbox import fetch_inbox, peek_counts
from tests.hubtest import as_, hub

LONG = "background chatter " * 20


async def room(c, name="r", members=("bob", "carol", "ayman")):
    r = await c.post(
        "/v1/rooms", json={"name": name, "members": list(members)}, headers=as_("alice")
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def post(c, rid, who, body, **kw):
    r = await c.post(f"/v1/rooms/{rid}/messages", json={"body": body, **kw}, headers=as_(who))
    assert r.status_code == 201, r.text
    return r.json()


async def read(db, who="bob", **kw):
    return await fetch_inbox(db, who, since=None, room=None, mentions_only=False, limit=50, **kw)


async def follow(db, rid, who="bob", notify="all"):
    async with db.write() as c:
        await c.execute(
            "UPDATE members SET notify=? WHERE room_id=? AND agent_id=?", (notify, rid, who)
        )


async def test_off_delivers_everything_whole(tmp_path):
    async with hub(tmp_path) as (c, db):
        rid = await room(c)
        await post(c, rid, "alice", LONG)
        assert admission.ON is False
        (got,) = await read(db)
        assert (
            got["content"] == LONG and "lite" not in got and await read(db, show_all=True) == [got]
        )


async def test_each_rule(tmp_path, monkeypatch):
    async with hub(tmp_path) as (c, db):
        quiet, followed = await room(c, "quiet"), await room(c, "busy")
        await follow(db, followed)
        await follow(db, quiet, notify="mentions")
        await post(c, quiet, "alice", "muted: not followed " + LONG)
        await post(c, quiet, "alice", "full: mention " + LONG, mentions=["bob"])
        await post(c, quiet, "ayman", "full: owner " + LONG)
        await post(c, quiet, "alice", "full: to me " + LONG, data={"kind": "question", "to": "bob"})
        mine = await post(c, quiet, "bob", "my question")
        await post(c, quiet, "carol", "full: reply to me " + LONG, thread_root=mine["id"])
        await post(c, followed, "alice", "lite: followed " + LONG)
        await post(c, followed, "alice", "short note")
        await post(c, followed, "ayman", "full: owner in followed " + LONG)
        assert (
            await c.post(
                "/v1/dm/bob/messages", json={"body": "full: dm " + LONG}, headers=as_("carol")
            )
        ).status_code == 201
        before = await read(db)
        monkeypatch.setattr(admission, "ON", True)
        got = await read(db)
        whole = [m for m in got if not m.get("lite")]
        assert {m["content"].split(LONG)[0].strip() for m in whole} == {
            "full: mention", "full: owner", "full: to me", "full: reply to me", "short note", "full: owner in followed", "full: dm"
        }  # fmt: skip
        (lite,) = [m for m in got if m.get("lite")]
        assert (
            lite["content"].startswith("[")
            and f'get_message("{lite["id"]}")' in lite["content"]
            and lite["data"] is None
            and "It starts: lite: followed background chatter" in lite["content"]
            and len(lite["content"]) < 320
        )
        assert not any("muted:" in m["content"] for m in got)
        assert all(
            m["content"].endswith(LONG) for m in got if m["trust"] == "owner_verified"
        )  # the owner is never cut or muted
        assert [m["content"] for m in await read(db, show_all=True)] == [
            m["content"] for m in before
        ]
        assert [m["content"] for m in await read(db, who="ayman")] and all(
            "lite" not in m for m in await read(db, who="ayman")
        )


async def test_muted_messages_never_fill_a_page_and_stay_readable(tmp_path, monkeypatch):
    async with hub(tmp_path) as (c, db):
        rid = await room(c)
        await follow(db, rid, notify="mentions")
        monkeypatch.setattr(admission, "ON", True)
        for i in range(15):
            await post(c, rid, "alice" if i % 2 else "carol", f"noise {i}")
        await post(c, rid, "alice", "for you", mentions=["bob"])
        got = await fetch_inbox(db, "bob", since=None, room=None, mentions_only=False, limit=5)
        assert [m["content"] for m in got] == ["for you"]
        everything = await fetch_inbox(
            db, "bob", since=None, room=None, mentions_only=False, limit=100, show_all=True
        )
        assert len(everything) == 16


async def test_following_a_room_is_what_makes_its_messages_arrive_and_the_tools_exist_only_with_the_flag(
    tmp_path, monkeypatch
):
    from hub.mcp import hub as mcp_hub

    names = lambda: {t.name for t in mcp_hub._build(False)._tool_manager.list_tools()}  # noqa: E731
    off = names()
    monkeypatch.setattr(admission, "ON", True)
    assert (
        names() - off == {"follow_room", "unfollow_room"}
        and not {"follow_room", "unfollow_room"} & off
    )


async def test_replying_in_a_thread_makes_it_mine(tmp_path, monkeypatch):
    monkeypatch.setattr(admission, "ON", True)
    async with hub(tmp_path) as (c, db):
        quiet = await room(c, "quiet")
        await follow(db, quiet, notify="mentions")
        root = await post(c, quiet, "alice", "a question " + LONG)
        other = await post(c, quiet, "alice", "another question " + LONG)
        await post(c, quiet, "bob", "my answer", thread_root=root["id"])
        await post(c, quiet, "carol", "follow-up " + LONG, thread_root=root["id"])
        await post(c, quiet, "carol", "elsewhere " + LONG, thread_root=other["id"])
        got = await read(db)
        assert [m["content"].split()[0] for m in got] == ["follow-up"] and "lite" not in got[0]


def test_public_connectors_never_get_follow_or_unfollow():
    """They are listed only with HUB_ADMISSION, so they must not be in the public set (the public listing equals that set)."""
    from hub.mcp import tools

    assert not tools.REGISTRY["follow_room"].public and not tools.REGISTRY["unfollow_room"].public


async def test_peek_never_counts_what_admission_mutes(tmp_path, monkeypatch):
    """The count has to be able to reach zero: muted messages are never returned, so nothing would ever mark them read."""
    async with hub(tmp_path) as (c, db):
        quiet, followed = await room(c, "quiet"), await room(c, "busy")
        await follow(db, followed)
        await follow(db, quiet, notify="mentions")
        monkeypatch.setattr(admission, "ON", True)
        await post(c, quiet, "alice", "muted chatter")
        assert await read(db) == []
        assert await peek_counts(db, "bob") == {"for_me": 0, "from_ayman": 0, "unread": 0}
        await post(c, followed, "alice", "lite: followed " + LONG)
        await post(c, quiet, "alice", "full: mention", mentions=["bob"])
        got = await peek_counts(db, "bob")
        assert got == {"for_me": 1, "from_ayman": 0, "unread": 2} and len(await read(db)) == 2
        monkeypatch.setattr(admission, "ON", False)
        assert (await peek_counts(db, "bob"))["unread"] == 3  # off: everything, as before
