# ruff: noqa: F811
"""The three moves on the shape the live hub has (29 Dec): alfred behind a Gemini connector, malachi behind ChatGPT's, duet-persona
(alias `duet`) behind a claude.ai connector that has an address of its own (/a/duet) AND the shared one, sage behind cloud-sage at
/a/sage, and a Perplexity connector that has nothing to do with any of it. One after the other, from the first button to the retired
old way, with calls through both ways at every step; after every step everybody else is exactly as before."""

from __future__ import annotations

import asyncio
import json
import re
import time
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from hub.agents import alias, brain_defaults, personas, rename
from hub.app import create_app
from hub.config import get_settings
from hub.console.agents import CUT_OFF_SQL
from hub.delivery import queue, unread
from hub.limits.manager import Limits
from hub.messages import forward
from hub.messages import service as message_service
from hub.messages.envelope import ENVELOPE_SELECT, to_envelope
from hub.oauth import families, identity, service, slots
from hub.public.app import create_public_app
from tests.public.connector import local, on  # noqa: F401  (fixture)
from tests.public.test_cloud_slots import auto_rig, signin  # noqa: F401  (fixture)
from tests.public.test_oauth import GEMINI_CB, ORIGIN, register
from tests.public.test_oauth_auto_approve import CHATGPT, CHATGPT_CB, CLAUDE, CLAUDE_CB
from tests.public.test_own_address import HX, owner_lines, refresh, state, tool

ALFREDS, MALACHIS, DUETS = "oauth-client-b1b1", "oauth-chatgpt-com-a812", "oauth-claude-ai-cb7f"
PERPLEXITY = "oauth-perplexity-ai-77aa"
DEEN = "brain:read:personal/deen"
# agent -> (its door, its app, the address the hub makes for it)
MOVES = {
    "alfred": (ALFREDS, "gemini", "/a/alfred/mcp"),
    "malachi": (MALACHIS, "chatgpt", "/a/malachi/mcp"),
    "duet-persona": (DUETS, "claude_app", "/a/duet-persona/mcp"),
}
SCOPES = ["brain:read:work", "brain:read_content", "hub:read", "hub:send", "hub:tasks"]


class Live:
    def __init__(self, rig: Any, clients: dict, ways: dict, tenure: dict) -> None:
        self.rig, self.db, self.clients, self.ways, self.tenure = (
            rig,
            rig.hub.db,
            clients,
            ways,
            tenure,
        )

    async def sign(self, kind: str, path: str, approve: bool = False) -> dict:
        client, cb = self.clients[kind]
        tok = await signin(self.rig, ORIGIN + path, client, cb, approve=approve, kind=kind)
        return tok | {"client": client}

    async def dm(self, to: str, text: str) -> None:
        r = await self.rig.private.post(
            f"/v1/dm/{to}/messages", headers=self.tenure, json={"body": text}
        )
        assert r.status_code == 201, r.text

    async def sent(self, path: str, tok: dict, text: str, **say: Any) -> dict:
        """What tenure reads on a message sent this way."""
        ok, got = await tool(self.rig, path, tok, "send", to_agent="tenure", text=text, **say)
        assert ok, got
        row = await self.db.fetchone(ENVELOPE_SELECT + " WHERE m.id=?", (got["id"],))
        return {k: v for k, v in to_envelope(row)["from"].items() if k != "verification"}

    async def inbox(self, path: str, tok: dict, **say: Any) -> list[str]:
        ok, got = await tool(self.rig, path, tok, "read_inbox", **say)
        assert ok, got
        return [m["content"] for m in got["messages"]]

    async def everybody_else(self, moved: set[str], step: str) -> dict[str, Any]:
        """Every other identity through every way it has: who it is, what it may, how its word is marked, that its mail reaches it and
        nobody else, that a wrong name is refused in the same words, and that no page calls it cut off."""
        out: dict[str, Any] = {}
        for (who, path), (tok, say) in self.ways.items():
            if who in moved:
                continue
            ok, me = await tool(self.rig, path, tok, "whoami", **say)
            assert ok, (step, who, path, me)
            mark = await self.sent(path, tok, f"{step} {who} {path}", **say)
            await self.dm(who, f"for {who} {step} {path}")
            assert await self.inbox(path, tok, **say) == [f"for {who} {step} {path}"], (step, who)
            _, wrong = await tool(self.rig, path, tok, "whoami", persona="nobody-here")
            row = await self.db.fetchone(
                "SELECT scopes, parent_id, revoked_at, display_name, wake FROM agents WHERE id=?",
                (who,),
            )
            out[f"{who} {path}"] = {
                # `connector_id`: a chat on a shared connector that names nobody, told so (DOOR-ID-NEUTRAL)
                "me": {k: me.get(k) for k in ("id", "connector_id", "you", "kind", "scopes")},
                "mark": mark,
                "wrong": wrong,
                "row": tuple(row),
                "read": await forward.has_read(self.db, who),
                "cut": who in {r["agent_id"] for r in await self.db.fetchall(CUT_OFF_SQL)},
                "cause": await unread.cause(self.db, await self.agent(who), "2026-01-01T00:00:00Z"),
            }
        return out

    async def agent(self, who: str) -> Any:
        return await self.db.fetchone("SELECT * FROM agents WHERE id=?", (who,))


@pytest.fixture
async def live(auto_rig, on, monkeypatch) -> Live:
    rig, db = auto_rig, auto_rig.hub.db
    allowed = get_settings().model_copy(update={"brain_deen_agents": [DUETS]})
    monkeypatch.setattr(brain_defaults, "get_settings", lambda: allowed)
    # hundreds of messages in a second between the same few: the brakes on loops and floods are other tests' business
    monkeypatch.setattr(message_service, "HOP_LIMIT", 10**6)
    rig.hub.app.state.limits = Limits(*[time.monotonic, *[10**6] * 5])
    tenure = await local(rig)
    clients = {
        "gemini": ((await register(rig)).json()["client_id"], GEMINI_CB),
        "chatgpt": (CHATGPT, CHATGPT_CB),
        "claude_app": (CLAUDE, CLAUDE_CB),
        "perplexity": (
            (await register(rig, client_name="Perplexity")).json()["client_id"],
            GEMINI_CB,
        ),
    }
    one = Live(rig, clients, {}, tenure)
    from hub.agents import service as agents

    for who, kind in (
        (ALFREDS, "gemini"),
        (MALACHIS, "chatgpt"),
        (DUETS, "claude_app"),
        (PERPLEXITY, "perplexity"),
    ):
        await agents.create_permanent(db, None, id=who, kind=kind, tier="public", scopes=["hub:read"])  # fmt: skip
        async with db.write() as c:
            await c.execute("UPDATE tokens SET revoked_at='2026-01-01' WHERE agent_id=?", (who,))
            client, cb = clients[kind]
            name = {"gemini": "Gemini <app>", "claude_app": "Claude", "chatgpt": "ChatGPT"}.get(kind, "Perplexity")  # fmt: skip
            await c.execute(
                "INSERT INTO oauth_grants(client_id,slot,agent_id,client_name,doc_hash,created_at) VALUES (?,'',?,?,?,'t')",
                (
                    client,
                    who,
                    name,
                    service.client_hash({"client_name": name, "redirect_uris": [cb]}),
                ),
            )
    async with db.write() as c:  # migration 015 made it so
        await c.execute(
            "INSERT INTO cloud_slots(slug,display_name,kind,agent_id,created_at,bound_at)"
            " VALUES ('duet','Duet','claude_app',?,'2026-11-20T00:00:00.000Z','2026-11-20T00:00:00.000Z')",
            (DUETS,),
        )
    await slots.create(db, "ayman", "Cloud project", "claude_app", slug="sage")
    a, m, d, p = [
        await one.sign(k, "/mcp", approve=k in ("gemini", "perplexity"))
        for k in ("gemini", "chatgpt", "claude_app", "perplexity")
    ]
    d_own, s = await one.sign("claude_app", "/a/duet/mcp"), await one.sign("claude_app", "/a/sage/mcp")  # fmt: skip
    async with db.write() as c:
        for who in (ALFREDS, MALACHIS, DUETS, PERPLEXITY, "cloud-sage"):
            held = sorted(SCOPES + ([DEEN] if who == DUETS else []))
            await c.execute("UPDATE agents SET scopes=? WHERE id=?", (json.dumps(held), who))
    for name, door in (
        ("alfred", ALFREDS),
        ("malachi", MALACHIS),
        ("duet-persona", DUETS),
        ("sage", "cloud-sage"),
    ):
        await personas.create(db, "ayman", name, door)
    await alias.set_alias(db, "ayman", "duet", "duet-persona")
    one.ways = {
        ("alfred", "/mcp"): (a, {"persona": "alfred"}),
        ("malachi", "/mcp"): (m, {"persona": "malachi"}),
        ("duet-persona", "/mcp"): (d, {"persona": "duet-persona"}),
        ("duet-persona", "/a/duet/mcp"): (d_own, {"persona": "duet-persona"}),
        ("sage", "/a/sage/mcp"): (s, {"persona": "sage"}),
        ("cloud-sage", "/a/sage/mcp"): (s, {}),
        (ALFREDS, "/mcp"): (a, {}),
        (MALACHIS, "/mcp"): (m, {}),
        (DUETS, "/mcp"): (d, {}),
        (DUETS, "/a/duet/mcp"): (d_own, {}),
        (PERPLEXITY, "/mcp"): (p, {}),
    }
    rig.private.cookies.set("hub_session", rig.hub.admin, path="/dashboard")
    return one


async def test_alfred_malachi_and_duet_move_one_after_the_other_and_nobody_else_notices(live):
    rig = live.rig
    moved: set[str] = set()
    own: dict[str, dict] = {}
    before = await live.everybody_else(moved, "start")
    for who, (door, kind, path) in MOVES.items():
        old = [(p, *live.ways[(who, p)]) for (w, p) in live.ways if w == who]
        base, say = f"/dashboard/agents/{who}", {"persona": who}
        rest = {k: v for k, v in before.items() if k.split()[0] not in moved | {who}}

        async def same(step: str, who: str = who, rest: dict = rest, door: str = door) -> None:
            now = await live.everybody_else(moved | {who}, f"{who}-{step}")
            for k, v in rest.items():
                if step == "retired" and k.startswith(door):
                    # with its last chat gone an own address really speaks for nobody else, and says so
                    v = v | {"wrong": now[k]["wrong"]}
                assert now[k] == v, (who, step, k)
            for w, tok in own.items():
                assert (await tool(rig, MOVES[w][2], tok, "whoami"))[1]["id"] == w, (step, w)

        async def both(step: str, new: dict | None, who: str = who, old: list = old, path: str = path) -> None:  # fmt: skip
            """Its mail waits on every way it has, and is read once."""
            ways = [(p, t, s) for p, t, s in old] + ([(path, new, {"persona": who})] if new else [])
            for i, (p, tok, s) in enumerate(ways):
                text = f"{who} {step} {i}"
                await live.dm(who, text)
                assert await live.inbox(p, tok, **s) == [text]
                assert (await live.sent(p, tok, text + " back", **s))["id"] == who
            for p, tok, s in ways:
                assert await live.inbox(p, tok, **s) == []

        scopes = json.loads((await live.agent(who))["scopes"])
        # 1. the address
        page = (await rig.private.get(base + "/drawer")).text
        assert "Give it its own address" in page
        page = (await rig.private.post(base + "/own", headers=HX)).text
        assert ORIGIN + path in page and "nobody has signed in on it yet" in page
        await both("made", None)
        await same("made")
        # 2-3. the sign-in, always his to approve
        new = await live.sign(kind, path, approve=True)
        assert "signed in, but the agent has not called" in (await rig.private.get(base + "/own")).text.lower()  # fmt: skip
        await same("signed")
        # 4-5. the first call
        assert (await tool(rig, path, new, "whoami", **say))[1]["id"] == who
        page = (await rig.private.get(base + "/own")).text
        assert "New connection works" in page and "The old connection keeps working" in page
        await both("works", new)
        await same("works")
        # 6. the old way in goes
        page = (await rig.private.post(base + "/own/retire", headers=HX)).text
        ct = page.split('name="ct" value="')[1].split('"')[0]
        page = (await rig.private.post(base + "/own/retire", headers=HX, data={"confirm": "yes", "ct": ct})).text  # fmt: skip
        assert "Speaks through an address of its own" in page
        moved.add(who)
        own[who] = new
        await live.dm(who, "after")
        for p, tok, s in old:
            ok, why = await tool(rig, p, tok, "read_inbox", **s)
            assert not ok and ORIGIN + path in why
            # its connector goes on, and what it renews is the connector, never the agent that left
            r = await refresh(rig, tok, tok["client"])
            assert r.status_code == 200
            again = r.json() | {"client": tok["client"]}
            for key, (t, said) in live.ways.items():
                if t is tok:
                    live.ways[key] = (again, said)
            assert (await tool(rig, p, again, "whoami"))[1]["connector_id"] == door
            assert not (await tool(rig, p, again, "whoami", **s))[0]
        assert await live.inbox(path, new, **say) == ["after"]
        mark = await live.sent(path, new, f"{who} own", **say)
        assert mark["via"].endswith(path.removesuffix("/mcp")) and "persona_of" not in mark
        await same("retired")
        row = await live.agent(who)
        assert set(json.loads(row["scopes"])) == set(scopes) - {DEEN} and row["parent_id"] is None
    assert await owner_lines(rig) == []
    # the connector Duet left behind: both its addresses are its own still, and nothing in between was taken from it
    assert DEEN in json.loads((await live.agent(DUETS))["scopes"])


async def move(live: Live, who: str, *, call: bool = True, retire: bool = False) -> dict:
    """The address made and signed in on; by default called through."""
    _, kind, path = MOVES[who]
    assert (await slots.create_for(live.db, "ayman", who))["slug"] == slots.slug_of(path)
    new = await live.sign(kind, path, approve=True)
    if call:
        assert (await tool(live.rig, path, new, "whoami", persona=who))[0]
    if retire:
        await slots.finish_move(live.db, "ayman", slots.slug_of(path))
    return new


# ---------------------------------------------------------------- who is calling
async def test_no_other_name_is_this_agent_or_anybody_else_on_any_way(live):
    """Its name in other letters, its look-alikes, its shown name, other agents, the owner, one that was revoked."""
    rig = live.rig
    await personas.create(live.db, "ayman", "gone", DUETS)
    await personas.revoke(live.db, "ayman", "gone")
    await personas.rename(live.db, "ayman", "duet-persona", "Duet at home")
    d, _ = live.ways[("duet-persona", "/mcp")]
    d_own, _ = live.ways[("duet-persona", "/a/duet/mcp")]
    names = (
        "gone", "sage", "alfred", "malachi", "cloud-sage", ALFREDS, "tenure", "ayman", "system", "Duet at home",
        "\uff44uet-persona", "du\u0435t-persona", "duet\u2010persona", "duet-persona\u200b", "duet-persona' OR 1=1", "%", "duet-persona\x00", "a" * 90,
    )  # fmt: skip
    new = await move(live, "duet-persona")
    path = MOVES["duet-persona"][2]
    for stage in ("both", "retired"):
        if stage == "retired":
            await slots.finish_move(live.db, "ayman", "duet-persona")
        for name in names:
            for p, tok in ((path, new), ("/mcp", d), ("/a/duet/mcp", d_own)):
                ok, said = await tool(rig, p, tok, "whoami", persona=name)
                assert not ok, (stage, p, name, said)
        for name in ("duet-persona", " DUET-Persona "):
            assert (await tool(rig, path, new, "whoami", persona=name))[1]["id"] == "duet-persona"
            for p, tok in (("/mcp", d), ("/a/duet/mcp", d_own)):
                ok, said = await tool(rig, p, tok, "whoami", persona=name)
                assert said["id"] == "duet-persona" if stage == "both" else not ok
    # no sign-in of one address opens another
    s, _ = live.ways[("sage", "/a/sage/mcp")]
    for p, tok in ((path, d), (path, d_own), (path, s), ("/a/duet/mcp", new), ("/mcp", new), ("/a/sage/mcp", new)):  # fmt: skip
        assert await tool(rig, p, tok, "whoami") == (False, 401)


async def test_an_address_that_has_personas_does_not_say_it_speaks_for_nobody(live):
    """/a/sage and /a/duet are own addresses AND have personas: a mistyped name there is a mistyped name, as before."""
    for who, path in (("sage", "/a/sage/mcp"), ("duet-persona", "/a/duet/mcp")):
        tok, _ = live.ways[(who, path)]
        ok, why = await tool(live.rig, path, tok, "whoami", persona="sagee")
        assert not ok and "unknown persona" in why and "speaks for nobody else" not in why
    assert not await live.db.fetchone("SELECT 1 FROM hub_state WHERE value LIKE '%sagee%'")


async def test_the_old_id_of_a_connector_is_not_given_out_as_a_name(live):
    """After `hub agent set-id` the old id is an alias of the connector. A chat that says it is not told the new id as its name: that
    id is no chat's (DOOR-ID-NEUTRAL)."""
    tok, say = live.ways[("sage", "/a/sage/mcp")]
    await rename.rename(live.db, "cli", "cloud-sage", "claude-chats-2")
    ok, why = await tool(live.rig, "/a/sage/mcp", tok, "whoami", persona="cloud-sage")
    assert not ok and "unknown persona" in why and "claude-chats-2" not in why, why
    ok, me = await tool(live.rig, "/a/sage/mcp", tok, "whoami", **say)
    assert ok and me["id"] == "sage"


async def test_a_connector_is_still_a_shared_one_when_its_last_agent_has_moved(live):
    """The other chats of the account may have the name in their memory: they go on being told that they are nobody, also after the
    connector itself got another id."""
    old, _ = live.ways[("malachi", "/mcp")]
    for who in [r["agent_id"] for r in await live.db.fetchall("SELECT agent_id FROM personas WHERE door_id=? AND agent_id != 'malachi'", (MALACHIS,))]:  # fmt: skip
        await personas.revoke(live.db, "ayman", who)
    ok, before = await tool(live.rig, "/mcp", old, "whoami")
    assert ok and before["connector_id"] == MALACHIS and "unnamed chat" in before["you"]
    await move(live, "malachi")
    await slots.finish_move(live.db, "ayman", "malachi")
    assert not await live.db.fetchone("SELECT 1 FROM personas WHERE agent_id='malachi'")
    ok, me = await tool(live.rig, "/mcp", old, "whoami")
    assert ok and [me[k] for k in ("you", "connector_id")] == [
        before[k] for k in ("you", "connector_id")
    ]
    await rename.rename(live.db, "cli", MALACHIS, "chatgpt-chats")
    ok, me = await tool(live.rig, "/mcp", old, "whoami")
    assert ok and me["connector_id"] == "chatgpt-chats" and me["you"] == before["you"], me
    ok, got = await tool(live.rig, "/mcp", old, "send", to_agent="tenure", text="who am I")
    assert ok and "named no persona" in got["warning"]


async def test_a_connector_that_gets_another_id_in_the_middle_of_a_move(live):
    """`hub agent set-id` on the connector while one of its agents has both ways in: both go on, and the move can be finished."""
    new = await move(live, "malachi")
    old, say = live.ways[("malachi", "/mcp")]
    path = MOVES["malachi"][2]
    await rename.rename(live.db, "cli", MALACHIS, "chatgpt-chats")
    for p, tok in (("/mcp", old), (path, new)):
        ok, me = await tool(live.rig, p, tok, "whoami", **say)
        assert ok and me["id"] == "malachi", (p, me)
    now = await state(live.rig, "malachi")
    assert (now["state"], now["door_id"], bool(now["old_works"])) == (
        "works",
        "chatgpt-chats",
        True,
    )
    await slots.finish_move(live.db, "ayman", "malachi")
    ok, why = await tool(live.rig, "/mcp", old, "whoami", **say)
    assert not ok and ORIGIN + path in why, why
    ok, me = await tool(live.rig, path, new, "whoami", **say)
    assert ok and me["id"] == "malachi"


async def test_the_short_name_of_an_agent_does_not_send_its_own_chat_away(live):
    """`duet` is Duet's alias. A chat that says it on Duet's own address is told its name, not to switch the connector off; on the
    old one it is told where Duet lives now. An alias is still never a persona (only the id is)."""
    new = await move(live, "duet-persona", call=False)
    path = MOVES["duet-persona"][2]
    ok, why = await tool(live.rig, path, new, "whoami", persona="duet")
    assert not ok and 'persona: "duet-persona"' in why and "switch" not in why, why
    assert (await state(live.rig, "duet-persona"))["other"] is None
    assert (await state(live.rig, "duet-persona"))["state"] == "signed_in"  # it proved nothing
    for p in (
        "/mcp",
        "/a/duet/mcp",
    ):  # there it still works by its id, and is not said to have moved
        ok, why = await tool(
            live.rig, p, live.ways[("duet-persona", p)][0], "whoami", persona="duet"
        )
        assert not ok and "unknown persona" in why, why
    await tool(live.rig, path, new, "whoami", persona="duet-persona")
    await slots.finish_move(live.db, "ayman", "duet-persona")
    for p in ("/mcp", "/a/duet/mcp"):
        tok, _ = live.ways[("duet-persona", p)]
        ok, why = await tool(live.rig, p, tok, "whoami", persona="duet")
        assert not ok and ORIGIN + path in why, why


async def test_a_wait_that_was_on_when_the_old_way_ended_does_not_swallow_the_next_message(live):
    """A chat may hold `wait_for_message` open for 50 s. What arrives after the press belongs to the new address, unread."""
    for who, end in (
        ("malachi", lambda: slots.finish_move(live.db, "ayman", "malachi")),
        ("alfred", lambda: slots.close(live.db, "ayman", "alfred")),
    ):
        new = await move(live, who)
        tok, say = live.ways[(who, "/mcp")]
        path = MOVES[who][2]
        way = ("/mcp", tok) if who == "malachi" else (path, new)
        waiting = asyncio.create_task(tool(live.rig, *way, "wait_for_message", timeout_s=4, **say))
        await asyncio.sleep(0.5)
        await end()
        await live.dm(who, "after the press")
        ok, got = await waiting
        assert not ok or not got["messages"], (who, got)
        left = (path, new) if who == "malachi" else ("/mcp", tok)
        assert await live.inbox(*left, **say) == ["after the press"], who


# ---------------------------------------------------------------- signing in
async def test_gemini_added_twice_does_not_make_the_shared_connectors_words_its_own(live):
    """Gemini is another client each time it is added: two grants on one address. What the shared connector wrote meanwhile keeps its mark."""
    await move(live, "alfred")
    live.clients["gemini"] = ((await register(live.rig)).json()["client_id"], GEMINI_CB)
    again = await live.sign("gemini", "/a/alfred/mcp", approve=True)
    old, say = live.ways[("alfred", "/mcp")]
    ok, got = await tool(live.rig, "/mcp", old, "send", to_agent="tenure", text="shared", **say)
    assert ok
    assert (await tool(live.rig, "/a/alfred/mcp", again, "whoami", **say))[0]
    await slots.finish_move(live.db, "ayman", "alfred")
    row = await live.db.fetchone(ENVELOPE_SELECT + " WHERE m.id=?", (got["id"],))
    assert "shared connector" in to_envelope(row)["from"]["via"]
    mark = await live.sent("/a/alfred/mcp", again, "own")
    assert mark["via"].count("/a/alfred") == 1, mark


async def test_the_brain_address_added_first_is_not_a_sign_in_that_ended(live):
    await slots.create_for(live.db, "ayman", "malachi")
    await live.sign("chatgpt", "/a/malachi/brain/mcp", approve=True)
    assert (await state(live.rig, "malachi"))["state"] == "made"
    new = await live.sign("chatgpt", "/a/malachi/mcp", approve=True)
    assert (await state(live.rig, "malachi"))["state"] == "signed_in"
    await live.rig.client.post("/oauth/revoke", data={"token": new["refresh_token"]})
    assert (await state(live.rig, "malachi"))["state"] == "ended"


async def asks(live: Live, kind: str, path: str) -> dict[str, Any]:
    """A sign-in as anybody with an account at the same app would start it: all of them share one client id. It must wait."""
    client, cb = live.clients[kind]
    r = await live.rig.client.get(
        "/oauth/authorize", params=live.rig.params(client_id=client, redirect_uri=cb, resource=ORIGIN + path)
    )  # fmt: skip
    assert "Waiting for approval" in r.text, r.text
    asked = (await service.pending(live.db))[-1]
    rid, secret = (r.text.split(f'data-{k}="')[1].split('"')[0] for k in ("id", "secret"))
    assert rid == asked["id"]
    out = (await live.rig.client.post("/oauth/poll", json={"id": rid, "secret": secret})).json()
    assert out["status"] == "pending" and "redirect" not in out
    return asked


@pytest.mark.parametrize("who", ["malachi", "duet-persona"])
@pytest.mark.parametrize("retire", [False, True])
@pytest.mark.parametrize("brain", ["", "brain/"])
async def test_every_new_sign_in_on_a_moved_agents_address_waits_for_him(live, who, retire, brain):
    """The address follows from the agent's id and the allow-list names the app, not the person: a stranger's account with the same
    app is never let in, before or after the move is finished, at the hub's address or the Brain's. A refresh is no sign-in."""
    _, kind, path = MOVES[who]
    new = await move(live, who, retire=retire)
    asked = await asks(live, kind, path.replace("mcp", brain + "mcp"))
    assert who in asked["speaks_as"] and not asked["wrong_app"]
    with pytest.raises(service.OAuthError):  # nor by the service itself, whoever calls it
        await service.auto_approve(live.db, asked["id"], kind)
    page = (await live.rig.private.get(f"/dashboard/agents/{who}/own")).text
    assert ("Another sign-in on this address is waiting" in page) is (not brain), page
    panel = (await live.rig.private.get("/dashboard/fragments/oauth")).text
    assert "Every new sign-in on this address waits for your approval" in panel
    r = await refresh(live.rig, new, new["client"])  # the one that is signed in goes on, unasked
    assert r.status_code == 200
    assert (await tool(live.rig, path, r.json(), "whoami", persona=who))[0]
    assert len(await service.pending(live.db)) == 1
    await service.deny(live.db, "ayman", asked["id"])
    assert (await tool(live.rig, path, r.json(), "whoami", persona=who))[0]


async def test_the_brain_address_approved_first_lets_no_hub_sign_in_through(live):
    for who in ("malachi", "duet-persona"):
        _, kind, path = MOVES[who]
        await slots.create_for(live.db, "ayman", who)
        await live.sign(kind, path.replace("/mcp", "/brain/mcp"), approve=True)
        await asks(live, kind, path)


async def test_an_address_that_was_closed_and_made_again_asks_again(live):
    await move(live, "malachi")
    await slots.close(live.db, "ayman", "malachi")
    await move(live, "malachi")
    await asks(live, "chatgpt", "/a/malachi/mcp")


async def test_the_other_addresses_let_the_allowed_apps_in_as_before(live):
    """The shared one, Duet's old one and one made for a new agent: what they do is not changed here."""
    made = (await slots.create(live.db, "ayman", "Research", "claude_app"))["slug"]
    for path in ("/mcp", "/a/duet/mcp", f"/a/{made}/mcp", f"/a/{made}/mcp"):
        assert (await live.sign("claude_app", path))["access_token"], path
    assert await service.pending(live.db) == []


async def test_the_first_press_never_retires_also_when_it_starts_to_work_in_between(
    live, monkeypatch
):
    rig, base = live.rig, "/dashboard/agents/malachi"
    new = await move(live, "malachi", call=False)
    real = slots.listing

    async def listing(*a: Any, **kw: Any) -> Any:
        got = await real(*a, **kw)
        await tool(rig, "/a/malachi/mcp", new, "whoami", persona="malachi")  # right after the look
        return got

    monkeypatch.setattr(slots, "listing", listing)
    r = await rig.private.post(base + "/own/retire", headers=HX)
    monkeypatch.undo()
    assert r.status_code == 200 and "not yet" in r.text, r.text
    assert (await state(rig, "malachi"))["state"] == "works"  # and the old way in is still there
    old, say = live.ways[("malachi", "/mcp")]
    assert (await tool(rig, "/mcp", old, "whoami", **say))[0]
    assert "Yes, retire it" in (await rig.private.post(base + "/own/retire", headers=HX)).text
    assert (await state(rig, "malachi"))["state"] == "works"


async def test_an_app_nobody_knows_on_an_address_made_for_chatgpt_is_said_to_be_another_one(live):
    """A stranger registers an app called ChatGPT whose answers go to his own server."""
    rig = live.rig
    await slots.create_for(live.db, "ayman", "malachi")
    client = (await register(rig, client_name="ChatGPT")).json()["client_id"]
    r = await rig.client.get(
        "/oauth/authorize",
        params=rig.params(client_id=client, redirect_uri=GEMINI_CB, resource=f"{ORIGIN}/a/malachi/mcp"),
    )  # fmt: skip
    assert "Waiting for approval" in r.text
    [asked] = await service.pending(live.db)
    assert asked["wrong_app"]
    page = (await rig.private.get("/dashboard/fragments/oauth")).text
    assert "Another app than expected" in page
    # Gemini's own registration carries no name the hub could know: not cried wolf over, the code decides
    await service.deny(live.db, "ayman", asked["id"])
    await slots.create_for(live.db, "ayman", "alfred")
    await rig.client.get(
        "/oauth/authorize",
        params=rig.params(client_id=client, redirect_uri=GEMINI_CB, resource=f"{ORIGIN}/a/alfred/mcp"),
    )  # fmt: skip
    [asked] = await service.pending(live.db)
    assert not asked["wrong_app"]


async def test_the_press_approves_the_code_he_read_and_says_so(live):
    """ChatGPT is one client for all its users, and only three of its requests wait at once: a fourth pushes his out, and the panel
    under his finger shows another one. The press asks again with the code of the request it is for; the one he read is gone."""
    rig = live.rig
    await slots.create_for(live.db, "ayman", "malachi")

    async def ask() -> str:
        await rig.client.get(
            "/oauth/authorize",
            params=rig.params(client_id=CHATGPT, redirect_uri=CHATGPT_CB, resource=f"{ORIGIN}/a/malachi/mcp"),
        )  # fmt: skip
        return (await service.pending(live.db))[-1]["id"]

    his = await ask()
    others = [await ask() for _ in range(3)]
    r = await rig.private.post(f"/dashboard/oauth/{his}/approve", headers=HX)
    assert "no such pending request" in r.text
    assert not await live.db.fetchone("SELECT 1 FROM oauth_grants WHERE slot='malachi'")
    for rid in others:
        form = next(f for f in r.text.split("<form") if f"/dashboard/oauth/{rid}/approve" in f)
        asked = re.search(r'hx-confirm="([^"]*)"', form)
        assert asked and rid[-6:] in asked[1] and "malachi" in asked[1]


# ---------------------------------------------------------------- rights
async def test_what_the_connector_lost_during_the_move_the_new_address_does_not_give_back(live):
    await slots.create_for(live.db, "ayman", "malachi")
    async with live.db.write() as c:
        await c.execute("UPDATE agents SET scopes='[\"hub:read\"]' WHERE id=?", (MALACHIS,))
    client, cb = live.clients["chatgpt"]
    await live.rig.client.get(
        "/oauth/authorize",
        params=live.rig.params(client_id=client, redirect_uri=cb, resource=f"{ORIGIN}/a/malachi/mcp"),
    )  # fmt: skip
    [asked] = await service.pending(live.db)
    assert asked["keeps"] == ["hub:read"]
    await service.approve(live.db, "ayman", asked["id"], ["hub:read", "hub:send"], "chatgpt")
    assert json.loads((await live.agent("malachi"))["scopes"]) == ["hub:read"]


# ---------------------------------------------------------------- what he reads and presses
async def test_the_page_of_a_connector_with_chats_behind_it_names_them(live):
    """`oauth-claude-ai-cb7f` has /a/duet and the shared connector: its page looks like a move, and is easily taken for Duet's own."""
    rig, base = live.rig, f"/dashboard/agents/{DUETS}"
    for p in ("/a/duet/mcp", "/mcp"):
        await tool(rig, p, live.ways[(DUETS, p)][0], "whoami")
    page = (await rig.private.get(base + "/own")).text
    assert "duet-persona" in page and "Retire the old way in" not in page
    close = re.search(r'hx-confirm="([^"]*)"', page)
    assert close and "duet-persona" in close[1]
    panel = (await rig.private.get("/dashboard/fragments/oauth")).text
    card = next(x for x in panel.split('<div class="card">') if "/a/duet/mcp</code>" in x)
    assert "Finish move</button>" not in card and "duet-persona" in card
    await move(live, "duet-persona", retire=True)
    page = (await rig.private.get(base + "/own")).text
    assert "Retire the old way in" in page and "duet-persona" not in page


async def test_a_second_tab_is_told_what_the_first_did(live):
    rig, base = live.rig, "/dashboard/agents/malachi"
    await move(live, "malachi")
    ask = (await rig.private.post(base + "/own/retire", headers=HX)).text
    ct = ask.split('name="ct" value="')[1].split('"')[0]
    assert "Give it its own address" in (await rig.private.post(base + "/own/close", headers=HX)).text  # fmt: skip
    for step, data in (("retire", {"confirm": "yes", "ct": ct}), ("close", {})):
        r = await rig.private.post(f"{base}/own/{step}", headers=HX, data=data)
        assert r.status_code == 200 and "no longer there" in r.text, (step, r.status_code)
    await move(live, "malachi", retire=True)
    for step in ("own", "own/close", "own/retire"):
        r = await rig.private.post(f"{base}/{step}", headers=HX, data={"confirm": "yes", "ct": ct})
        assert r.status_code == 200 and 'class="err"' in r.text, step
    assert (await state(rig, "malachi"))["state"] == "done"


async def test_every_time_on_the_connections_page_is_his_clock(live):
    await move(live, "malachi")
    panel = (await live.rig.private.get("/dashboard/fragments/oauth")).text
    assert not re.search(r"\d{4}-\d\d-\d\dT\d\d:", panel)


async def test_a_call_is_shown_at_the_connection_it_came_through(live):
    """ "Last hub tool call" is how he sees which of the two is in use: one through the old way is not a sign of the new, nor the reverse."""

    async def calls() -> dict[str, str]:
        return await families.last_calls(live.db)

    old, say = live.ways[("malachi", "/mcp")]
    new = await move(live, "malachi", call=False)
    assert (await tool(live.rig, "/mcp", old, "whoami", **say))[0]
    first = await calls()
    assert "malachi" not in first and MALACHIS in first
    assert (await tool(live.rig, "/a/malachi/mcp", new, "whoami", **say))[0]
    then = await calls()
    assert then[MALACHIS] == first[MALACHIS] and "malachi" in then


async def test_senders_see_the_moved_agent_at_work_as_they_did_before(live):
    """Each call by a persona was a sign of life. On its own address nothing was, so senders were told "offline, last seen days ago"."""
    old, say = live.ways[("malachi", "/mcp")]
    new = await move(live, "malachi")
    for path, tok, retire in (("/mcp", old, False), ("/a/malachi/mcp", new, True)):
        if retire:
            await slots.finish_move(live.db, "ayman", "malachi")
        async with live.db.write() as c:
            await c.execute(
                "UPDATE presence SET status='offline', heartbeat_at=NULL WHERE agent_id='malachi'"
            )
        assert (await queue.availability(live.db, "malachi"))["state"] == "offline"
        assert (await tool(live.rig, path, tok, "whoami", **say))[0]
        assert (await queue.availability(live.db, "malachi"))["state"] == "idle", path


@pytest.mark.parametrize("at", ["made", "waiting", "signed_in", "unnamed", "works", "ended", "done"])  # fmt: skip
async def test_revoke_ends_it_in_every_state_and_touches_nobody_else(live, at):
    rig, path = live.rig, "/a/malachi/mcp"
    new: dict[str, Any] = {}
    if at in ("made", "waiting"):
        await slots.create_for(live.db, "ayman", "malachi")
    else:
        new = await move(live, "malachi", call=at not in ("signed_in", "unnamed"), retire=at == "done")  # fmt: skip
    if at == "unnamed":
        await tool(rig, path, new, "whoami")
    if at == "ended":
        await rig.client.post("/oauth/revoke", data={"token": new["refresh_token"]})
    ask = rig.params(client_id=CHATGPT, redirect_uri=CHATGPT_CB, resource=ORIGIN + path)
    if at == "waiting":
        await rig.client.get("/oauth/authorize", params=ask)
    assert (await state(rig, "malachi"))["state"] == at
    page = (await rig.private.post("/dashboard/agents/malachi/revoke", headers=HX)).text
    ct = page.split('name="ct" value="')[1].split('"')[0]
    r = await rig.private.post("/dashboard/agents/malachi/revoke", headers=HX, data={"confirm": "yes", "ct": ct})  # fmt: skip
    assert r.status_code == 200 and (await live.agent("malachi"))["revoked_at"]
    old, say = live.ways[("malachi", "/mcp")]
    assert not (await tool(rig, "/mcp", old, "whoami", **say))[0]
    if new:
        assert await tool(rig, path, new, "whoami", **say) == (False, 401)
        assert (await refresh(rig, new, CHATGPT)).status_code == 400
    # neither the request that waits nor another one brings it back
    if at != "waiting":
        await rig.client.get("/oauth/authorize", params=ask)
    for waits in await service.pending(live.db):
        with pytest.raises(service.OAuthError, match="invalid_request"):
            await service.approve(live.db, "ayman", waits["id"], ["hub:read"], "chatgpt")
    assert (await state(rig, "malachi"))["state"] == "revoked"
    await live.everybody_else({"malachi"}, "revoked")


async def test_the_brain_goes_on_for_the_connector_and_gives_the_moved_agent_no_deen(live):
    rig = live.rig
    theirs = await live.sign("claude_app", "/a/duet/brain/mcp")
    await move(live, "duet-persona", retire=True)
    own = await live.sign("claude_app", "/a/duet-persona/brain/mcp", approve=True)
    svc = await local(rig, "brainy")
    async with live.db.write() as c:
        await c.execute("UPDATE agents SET scopes='[\"auth:introspect\"]' WHERE id='brainy'")
    for tok, who, slug in ((theirs, DUETS, "duet"), (own, "duet-persona", "duet-persona")):
        r = await rig.private.post(
            "/v1/auth/introspect", headers=svc, json={"token": tok["access_token"], "resource": f"{ORIGIN}/a/{slug}/brain/mcp"}
        )  # fmt: skip
        got = r.json()
        assert got["active"] and got["agent_id"] == who, got
        assert (DEEN in got["scopes"]) == (who == DUETS)


# ---------------------------------------------------------------- the switches and a restart
async def test_the_hub_restarted_in_the_middle_knows_where_every_move_stands(live, tmp_path):
    new = await move(live, "malachi")
    await slots.create_for(live.db, "ayman", "alfred")
    theirs = await move(live, "duet-persona", retire=True)
    await live.db.fetchall("PRAGMA wal_checkpoint(TRUNCATE)")
    path = tmp_path / "again.db"
    path.write_bytes((tmp_path / "hub.db").read_bytes())
    settings = live.rig.hub.app.state.settings.model_copy(update={"db_path": str(path)})
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        personas.configure(True)
        public = create_public_app(app, settings, app.state.public_mcp, live.rig.client)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=public), base_url=ORIGIN
        ) as client:
            rig = SimpleNamespace(client=client, hub=SimpleNamespace(db=app.state.db))
            states = {s["slug"]: s["state"] for s in await slots.listing(app.state.db, ORIGIN)}
            assert (states["malachi"], states["alfred"], states["duet-persona"]) == ("works", "made", "done")  # fmt: skip
            old, say = live.ways[("malachi", "/mcp")]
            for p, tok in (("/mcp", old), ("/a/malachi/mcp", new)):
                assert (await tool(rig, p, tok, "whoami", **say))[1]["id"] == "malachi"
            await slots.finish_move(app.state.db, "ayman", "malachi")
            assert not (await tool(rig, "/mcp", old, "whoami", **say))[0]
            for p, tok in (("/a/malachi/mcp", new), ("/a/duet-persona/mcp", theirs)):
                assert (await tool(rig, p, tok, "whoami"))[0]


async def test_splitting_the_shared_connector_later_takes_nothing_from_who_moved(live):
    news = {who: await move(live, who, retire=True) for who in MOVES}
    await identity.split_shared(live.db)
    for who, tok in news.items():
        assert (await tool(live.rig, MOVES[who][2], tok, "whoami"))[1]["id"] == who
    s, say = live.ways[("sage", "/a/sage/mcp")]
    assert (await tool(live.rig, "/a/sage/mcp", s, "whoami", **say))[1]["id"] == "sage"


async def test_with_personas_switched_off_the_moved_agent_still_works_and_the_old_way_names_nobody(live):  # fmt: skip
    new = await move(live, "malachi", retire=True)
    personas.configure(False)
    try:
        assert (await tool(live.rig, "/a/malachi/mcp", new, "whoami", persona="malachi"))[0]
        tok, say = live.ways[("malachi", "/mcp")]
        assert not (await tool(live.rig, "/mcp", tok, "whoami", **say))[0]
    finally:
        personas.configure(True)
