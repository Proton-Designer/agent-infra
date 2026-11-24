"""TASK-142: emoji reactions. Toggle, members only, a fixed emoji set, the §9 envelope carries them, the author is told (stream event,
read_inbox notices, REST cursor), nobody is woken, Ayman's reaction is owner_verified (and still only informational)."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from hub.agents.service import create_permanent
from hub.auth import scopes as sc
from hub.limits import get_limits
from hub.limits.manager import Limits
from hub_channel.push import Pusher
from tests.mcp.conftest import Env, parse, with_env

pytestmark = pytest.mark.asyncio


def api(env: Env) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=env.app), base_url="http://test")


def H(env: Env, who: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {env.tokens[who]}"}


async def dm(env: Env, c: httpx.AsyncClient, frm: str, to: str, text: str) -> dict:
    r = await c.post(f"/v1/dm/{to}/messages", json={"body": text}, headers=H(env, frm))
    assert r.status_code == 201, r.text
    return r.json()


async def owner(env: Env) -> None:
    made = await create_permanent(env.app.state.db, None, id="ayman", kind="human", tier="owner",
                                  scopes=sorted(sc.ALL_SCOPES), allow_owner=True)  # fmt: skip
    env.tokens["ayman"] = made.token


@with_env
async def test_toggle_envelope_and_canonical_emoji(env: Env):
    await env.agent("alice")
    await env.agent("bob")  # noqa: E702
    async with api(env) as c:
        m = await dm(env, c, "alice", "bob", "ship it?")
        r = await c.post(
            f"/v1/messages/{m['id']}/reactions", json={"emoji": "👍"}, headers=H(env, "bob")
        )
        assert r.status_code == 200 and r.json()["added"] is True
        assert r.json()["reactions"] == [{"emoji": "👍", "count": 1, "by": ["bob"]}]
        r2 = await c.post(
            f"/v1/messages/{m['id']}/reactions", json={"emoji": "❤"}, headers=H(env, "alice")
        )  # no variation selector
        assert r2.json()["emoji"] == "❤️"
        await c.post(
            f"/v1/messages/{m['id']}/reactions", json={"emoji": "👍"}, headers=H(env, "alice")
        )
        hist = (await c.get(f"/v1/rooms/{m['room_id']}/messages", headers=H(env, "bob"))).json()[
            "messages"
        ]
        assert hist[-1]["reactions"] == [
            {"emoji": "👍", "count": 2, "by": ["bob", "alice"]},
            {"emoji": "❤️", "count": 1, "by": ["alice"]},
        ]
        assert (
            hist[-1]["trust"] == "untrusted_peer_content"
        )  # a reaction does not change the message's trust
        # react again = remove
        off = await c.post(
            f"/v1/messages/{m['id']}/reactions", json={"emoji": "👍"}, headers=H(env, "bob")
        )
        assert off.json()["added"] is False
        hist = (await c.get(f"/v1/rooms/{m['room_id']}/messages", headers=H(env, "bob"))).json()[
            "messages"
        ]
        assert {e["emoji"]: e["by"] for e in hist[-1]["reactions"]} == {
            "👍": ["alice"],
            "❤️": ["alice"],
        }
        # a message with none carries an empty list; the inbox envelope carries them too
        got = (await c.get("/v1/inbox", params={"since": 0}, headers=H(env, "bob"))).json()[
            "messages"
        ]
        assert got[-1]["reactions"] == hist[-1]["reactions"]
        aud = await env.app.state.db.fetchall(
            "SELECT detail FROM audit_log WHERE action='message.react'"
        )
        assert len(aud) == 4 and json.loads(aud[0]["detail"])["added"] is True


@with_env
async def test_refusals_non_member_bad_emoji_unknown_message_read_only_scope(env: Env):
    for a in ("alice", "bob", "carol"):
        await env.agent(a)
    ro = await create_permanent(
        env.app.state.db, None, id="ro", kind="claude_code", tier="local", scopes=["hub:read"]
    )
    env.tokens["ro"] = ro.token
    async with api(env) as c:
        m = await dm(env, c, "alice", "bob", "private")
        url = f"/v1/messages/{m['id']}/reactions"
        assert (
            await c.post(url, json={"emoji": "👍"}, headers=H(env, "carol"))
        ).status_code == 403  # not in the room
        assert (await c.post(url, json={"emoji": "🔥"}, headers=H(env, "bob"))).status_code == 422
        assert (
            await c.post(url, json={"emoji": "hello"}, headers=H(env, "bob"))
        ).status_code == 422
        assert (
            await c.post("/v1/messages/nope/reactions", json={"emoji": "👍"}, headers=H(env, "bob"))
        ).status_code == 404
        assert (await c.post(url, json={"emoji": "👍"}, headers=H(env, "ro"))).status_code == 403
        n = await env.app.state.db.fetchone("SELECT COUNT(*) AS n FROM message_reactions")
        assert n["n"] == 0


@with_env
async def test_the_author_is_told_room_members_see_the_chip_live_and_no_wake_or_message_tap(
    env: Env,
):
    for a in ("alice", "bob", "carol"):
        await env.agent(a)
    notifier = env.app.state.notifier
    async with api(env) as c:
        m = await dm(
            env,
            c,
            "alice",
            "bob",
            "first message of mine to be reacted to, long enough to be cut in the notice " * 2,
        )
        sa, sb, sc_ = (notifier.subscribe(x, "local", 50) for x in ("alice", "bob", "carol"))
        tap, rtap = notifier.tap(), notifier.tap_reactions()
        await c.post(
            f"/v1/messages/{m['id']}/reactions", json={"emoji": "🎉"}, headers=H(env, "bob")
        )
        for sub in (sa, sb):  # the room's members get the event, with the new chip state
            t, ev = sub.queue.get_nowait()
            assert (
                t == "reaction"
                and ev["message_id"] == m["id"]
                and ev["emoji"] == "🎉"
                and ev["by"] == "bob"
            )
            assert (
                ev["reactions"] == [{"emoji": "🎉", "count": 1, "by": ["bob"]}]
                and ev["author"] == "alice"
            )
            assert ev["trust"] == "untrusted_peer_content" and "never approves" in ev["note"]
        assert sc_.queue.empty()  # carol is not in the room
        assert rtap.queue.get_nowait()[0] == "reaction"  # the dashboard feed
        assert (
            tap.queue.empty()
        )  # the MESSAGE tap (it drives wakes and bridges) never sees a reaction
        # the author's REST feed: after the cursor, once; mark read; nothing again
        r = (await c.get("/v1/reactions", headers=H(env, "alice"))).json()
        (n,) = r["reactions"]
        assert (
            n["by"] == "bob"
            and n["emoji"] == "🎉"
            and n["seq"] == m["seq"]
            and n["trust"] == "untrusted_peer_content"
        )
        assert n["text"].startswith(
            f"bob reacted 🎉 to your message #{m['seq']} ('first message of mine"
        ) and n["text"].endswith("…')")
        await c.post("/v1/reactions/read", json={"up_to": r["next_since"]}, headers=H(env, "alice"))
        assert (await c.get("/v1/reactions", headers=H(env, "alice"))).json()["reactions"] == []
        # I do not get notices about my own reaction, and the reactor's own list is empty
        await c.post(
            f"/v1/messages/{m['id']}/reactions", json={"emoji": "👍"}, headers=H(env, "alice")
        )
        assert (await c.get("/v1/reactions", headers=H(env, "alice"))).json()["reactions"] == []
        assert (await c.get("/v1/reactions", headers=H(env, "bob"))).json()["reactions"] == []
        # removing a reaction tells nobody
        await c.post(
            f"/v1/messages/{m['id']}/reactions", json={"emoji": "🎉"}, headers=H(env, "bob")
        )
        assert (
            await c.get("/v1/reactions", headers=H(env, "alice"), params={"since": r["next_since"]})
        ).json()["reactions"] == []
        for s in (sa, sb, sc_):
            notifier.unsubscribe(s)
        notifier.untap(tap)
        notifier.untap_reactions(rtap)  # noqa: E702


@with_env
async def test_mcp_react_tool_end_to_end_and_read_inbox_and_wait_show_it(env: Env):
    await env.agent("alice")
    await env.agent("bob")  # noqa: E702
    async with env.session("alice") as a, env.session("bob") as b:
        sent = parse(await a.call_tool("send", {"to_agent": "bob", "text": "build is green"}))
        assert "react" in {t.name for t in (await b.list_tools()).tools}
        waiter = asyncio.create_task(a.call_tool("wait_for_message", {"timeout_s": 20}))
        await asyncio.sleep(0.3)
        assert not waiter.done()
        res = parse(await b.call_tool("react", {"message_id": sent["id"], "emoji": "✅"}))
        assert res["added"] is True and res["reactions"] == [
            {"emoji": "✅", "count": 1, "by": ["bob"]}
        ]
        woke = parse(
            await asyncio.wait_for(waiter, 5)
        )  # the reaction ends the author's wait (no message needed)
        (n,) = woke["reactions"]
        assert (
            woke["messages"] == []
            and n["by"] == "bob"
            and n["emoji"] == "✅"
            and n["message_id"] == sent["id"]
        )
        assert (
            parse(await a.call_tool("read_inbox", {}))["reactions"] == []
        )  # shown once (cursor advanced)
        # bob reads the message with the chip in the envelope; toggling off through the tool
        hist = parse(
            await b.call_tool(
                "get_history", {"room": "dm:alice:bob" if False else woke["reactions"][0]["room"]}
            )
        )
        assert hist["messages"][-1]["reactions"][0]["emoji"] == "✅"
        off = parse(await b.call_tool("react", {"message_id": sent["id"], "emoji": "✅"}))
        assert off["added"] is False and off["reactions"] == []
        bad = await b.call_tool("react", {"message_id": sent["id"], "emoji": "🔥"})
        assert bad.is_error


@with_env
async def test_an_owner_reaction_is_owner_verified_and_agents_reactions_are_not(env: Env):
    await env.agent("alice")
    await env.agent("bob")  # noqa: E702
    await owner(env)
    async with api(env) as c:
        await dm(env, c, "ayman", "alice", "hello")  # opens the DM
        m = await dm(env, c, "alice", "ayman", "done, please confirm")
        room_msgs = (
            await c.get(f"/v1/rooms/{m['room_id']}/messages", headers=H(env, "ayman"))
        ).json()["messages"]
        assert room_msgs[-1]["id"] == m["id"]
        r = await c.post(
            f"/v1/messages/{m['id']}/reactions", json={"emoji": "👍"}, headers=H(env, "ayman")
        )
        assert r.status_code == 200
        (n,) = (await c.get("/v1/reactions", headers=H(env, "alice"))).json()["reactions"]
        assert (
            n["by"] == "ayman" and n["trust"] == "owner_verified" and "never approves" in n["note"]
        )
        m2 = await dm(env, c, "alice", "bob", "x")
        await c.post(
            f"/v1/messages/{m2['id']}/reactions", json={"emoji": "👍"}, headers=H(env, "bob")
        )
        (n2,) = (await c.get("/v1/reactions", headers=H(env, "alice"))).json()["reactions"][1:]
        assert n2["by"] == "bob" and n2["trust"] == "untrusted_peer_content"

        # the channel push labels it the same way
        class Srv:
            def __init__(self):
                self.sent = []  # noqa: E704

            async def notify_channel(self, content, meta):
                self.sent.append((content, meta))  # noqa: E704

        class Link:
            def __init__(self):
                self.cur = []  # noqa: E704

            async def reactions(self, since):
                return {"reactions": self.cur, "next_since": 9}  # noqa: E704

        from hub_channel.config import Settings as CS

        link, srv = Link(), Srv()
        p = Pusher(link, srv, CS())  # type: ignore[arg-type]
        assert await p.push_reactions() == 0 and srv.sent == []  # the first call only baselines
        link.cur = [n, n2]
        assert await p.push_reactions() == 2
        assert [m_["trust"] for _, m_ in srv.sent] == ["owner_verified", "untrusted_peer_content"]
        assert (
            all(m_["kind"] == "reaction" for _, m_ in srv.sent)
            and json.loads(srv.sent[0][0].replace("\\u0026", "&"))["emoji"] == "👍"
        )


@with_env
async def test_reactions_are_rate_limited_like_sends_and_audited(env: Env):
    await env.agent("alice")
    await env.agent("bob")  # noqa: E702
    env.app.state.limits = Limits(reacts_per_min=2)
    async with api(env) as c:
        m = await dm(env, c, "alice", "bob", "spam target")
        url = f"/v1/messages/{m['id']}/reactions"
        codes = [
            (await c.post(url, json={"emoji": e}, headers=H(env, "bob"))).status_code
            for e in ("👍", "👎", "🎉")
        ]
        assert codes == [200, 200, 429]
        assert get_limits(env.app.state).reacts is not None
        rows = await env.app.state.db.fetchall(
            "SELECT detail FROM audit_log WHERE action='limit.rate'"
        )
        assert json.loads(rows[0]["detail"])["scope"] == "react"


@with_env
async def test_dashboard_react_route_stream_and_page_chips(env: Env):
    await env.agent("alice")
    await owner(env)
    async with api(env) as c:
        await dm(env, c, "ayman", "alice", "hi alice")
        m = await dm(env, c, "alice", "ayman", "ready")
        c.cookies.set("hub_session", env.tokens["ayman"], path="/dashboard")
        h = {"HX-Request": "true"}
        assert (
            await c.post(f"/dashboard/messages/{m['id']}/react", data={"emoji": "👀"})
        ).status_code == 403  # CSRF header
        r = await c.post(f"/dashboard/messages/{m['id']}/react", data={"emoji": "👀"}, headers=h)
        assert r.status_code == 200 and r.json()["reactions"] == [
            {"emoji": "👀", "count": 1, "by": ["ayman"]}
        ]
        page = (await c.get(f"/dashboard/channels/{m['room_id']}")).text
        assert (
            'data-emoji="👀"' in page and "mine" in page and 'class="ts"' in page
        )  # chip (mine) and a timestamp element
        (n,) = (await c.get("/v1/reactions", headers=H(env, "alice"))).json()["reactions"]
        assert n["by"] == "ayman" and n["trust"] == "owner_verified"
        from hub.messages.reactions import ALLOWED

        assert all(
            f'data-pickemoji="{e}"' in page for e in ALLOWED
        )  # the picker offers exactly the allowed set
        assert page.count("data-pickemoji=") == len(ALLOWED)
