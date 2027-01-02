"""CHAT-NAMES (item 32): an unnamed chat asks for a name, only the owner answers, and a name that waits, was refused or has
ended does nothing. In-process hub; the "door" is a public-tier connector agent."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from hub.agents import personas
from hub.agents import personas_fields as fields
from hub.agents import personas_requests as names
from hub.agents.service import AgentError, create_permanent
from hub.auth import scopes as sc
from hub.auth.deps import AuthContext
from hub.auth.tokens import in_seconds
from hub.console import home_next_view
from hub.delivery.reaper import reap_once
from hub.messages import attention
from hub.rooms.errors import HubError
from hub.trust import service as trust
from tests.mcp.conftest import Env, open_env
from tests.mcp.test_personas import DOOR, OTHER, call, make, ok

PLAIN = "oauth-www-perplexity-ai-cccc"  # a connector nobody has named a chat on


@contextlib.asynccontextmanager
async def env_with(tmp_path, mode: str = "ask") -> AsyncIterator[Env]:
    with pytest.MonkeyPatch.context() as m:
        m.setenv("HUB_CHAT_KEYS", "1")
        m.setenv("HUB_CHAT_NAMES", mode)
        try:
            async with open_env(tmp_path) as env:
                await env.agent(DOOR, kind="claude_app", tier="public")
                await env.agent(OTHER, kind="chatgpt", tier="public")
                await env.agent(PLAIN, kind="perplexity", tier="public")
                await env.agent("peer")
                await make(env, "sage", DOOR)
                await make(env, "other-one", OTHER)
                yield env
        finally:
            personas.configure(False)
            names.configure("ask")


async def row(env: Env, sql: str, *args: Any) -> Any:
    return await env.app.state.db.fetchone(sql, args)


async def sql(env: Env, text: str, *args: Any) -> None:
    async with env.app.state.db.write() as c:
        await c.execute(text, args)


async def ask(session: Any, name: str = "legion", purpose: str = "sets up the laptop") -> Any:
    return await ok(session, "register_self", name=name, purpose=purpose)


async def tap(env: Env, name: str, answer: str) -> None:
    got = [r for r in await names.waiting(env.app.state.db) if r["name"] == name]
    await names.decide(env.app.state.db, "ayman", got[0]["id"], answer)


async def refused(session: Any, tool: str, /, **args: Any) -> str:
    bad, out = await call(session, tool, **args)
    assert bad, (tool, out)
    return str(out)


async def untouched(env: Env, door: str = DOOR) -> None:
    got = await row(env, "SELECT purpose, agent_type FROM agents WHERE id=?", door)
    assert (got["purpose"], got["agent_type"]) == (None, None)


async def test_a_request_writes_nothing_on_the_connector_and_a_waiting_name_does_nothing(tmp_path):
    async with env_with(tmp_path) as env, env.session(DOOR) as door:
        first = await ok(door, "whoami")
        assert "register_self(name=" in first["you"] and "ask Ayman" not in first["you"]
        got = await ask(door)
        assert (got["named"], got["waiting"]) == (False, "legion")
        assert 'persona: "legion"' in got["next"] and "No need to ask again" in got["next"]
        assert (await ask(door))["waiting"] == "legion"  # asked again: still one request
        assert len(await names.waiting(env.app.state.db)) == 1
        await untouched(env)
        assert await row(env, "SELECT 1 FROM agents WHERE id='legion'") is None
        for tool, args in (
            ("whoami", {}),
            ("read_inbox", {}),
            ("send", {"to_agent": "peer", "text": "from a name nobody gave"}),
            ("register_self", {"purpose": "x"}),
        ):
            said = await refused(door, tool, persona="legion", **args)
            assert "waits for Ayman" in said, said
        async with env.session("peer") as peer:
            assert (await ok(peer, "read_inbox"))["messages"] == []


async def test_an_old_tool_list_names_itself_in_the_purpose_and_nothing_else_is_written(tmp_path):
    async with env_with(tmp_path) as env, env.session(DOOR) as door:
        got = await ok(door, "register_self", purpose="legion: sets up the laptop")
        assert got["waiting"] == "legion"
        assert (await names.waiting(env.app.state.db))[0]["purpose"] == "sets up the laptop"
        for args in (
            {"purpose": "I set up laptops"},
            {"type": "cloud-app-connector"},
            {"name": "bare"},
        ):
            said = await ok(door, "register_self", **args)
            assert said["named"] is False and "register_self(name=" in said["how"]
        assert len(await names.waiting(env.app.state.db)) == 1
        await untouched(env)


async def test_a_connector_without_any_name_yet_is_never_written_on_either(tmp_path):
    async with env_with(tmp_path) as env, env.session(PLAIN) as s:
        me = await ok(s, "whoami")
        assert (
            me["id"] == PLAIN
            and "register_self(name=" in me["a_name_of_your_own"]
            and me["a_name_of_your_own"].startswith("You need no name for a question")
            and "you" not in me
        )
        assert (await ok(s, "register_self", purpose="searches the web"))["named"] is False
        await untouched(env, PLAIN)
        assert (await ask(s, "finder", "searches"))["waiting"] == "finder"


async def test_one_agents_own_address_is_not_a_shared_connector(tmp_path):
    async with env_with(tmp_path) as env:
        db = env.app.state.db
        await env.agent("duet-like", kind="claude_app", tier="public")
        await sql(env, "INSERT INTO cloud_slots(slug, display_name, kind, agent_id, created_at) VALUES ('duet','d','claude_app','duet-like','t')")  # fmt: skip
        who = AuthContext("duet-like", "claude_app", "public", "permanent", None, frozenset(), "t1", "https://x.test/a/duet/mcp")  # fmt: skip
        assert await names.shared(db, who) is False
        assert await names.shared(db, replace(who, audience="https://x.test/mcp")) is True
        for other in (
            replace(who, tier="local"),
            replace(who, kind="claude_code"),
            replace(who, door_id=DOOR),
        ):
            assert await names.shared(db, replace(other, audience="https://x.test/mcp")) is False


async def test_only_the_owner_answers(tmp_path):
    async with env_with(tmp_path) as env:
        db = env.app.state.db
        async with env.session(DOOR) as door:
            await ask(door)
        boss = await env.agent("boss")
        admin = (
            await create_permanent(
                db,
                None,
                id="ayman",
                kind="human",
                tier="owner",
                scopes=sorted(sc.ALL_SCOPES),
                allow_owner=True,
            )
        ).token
        ident = (await names.waiting(db))[0]["id"]
        base = "http://127.0.0.1:8700"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=env.app), base_url=base
        ) as api:
            for token in (boss, env.tokens[DOOR], env.tokens[OTHER]):
                h = {"Authorization": f"Bearer {token}"}
                assert (await api.get("/v1/personas/requests", headers=h)).status_code == 403
                r = await api.post(
                    f"/v1/personas/requests/{ident}", json={"answer": "keep"}, headers=h
                )
                assert r.status_code == 403, r.text
            assert [r["name"] for r in await names.waiting(db)] == ["legion"]
            assert await row(env, "SELECT 1 FROM agents WHERE id='legion'") is None
        web = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=env.app, client=("127.0.0.1", 5)), base_url=base
        )
        async with web:
            path = f"/dashboard/personas/requests/{ident}/yes"
            assert (await web.post(path, headers={"HX-Request": "true"})).status_code in (
                303,
                401,
                403,
            )
            assert (await web.post("/dashboard/login", data={"token": admin})).status_code == 303
            page = (await web.get("/dashboard/agents")).text
            assert (
                'data-qa="persona-asked"' in page
                and "written by the chat: sets up the laptop" in page
            )
            assert (
                await web.post(path)
            ).status_code == 403  # no HX header: another page cannot tap for him
            assert await row(env, "SELECT 1 FROM agents WHERE id='legion'") is None
            r = await web.post(path, headers={"HX-Request": "true"})
            assert r.status_code == 200 and 'data-qa="persona-asked"' not in r.text, r.text
            assert "for now: ends" in r.text
            r = await web.post(path, headers={"HX-Request": "true"})
            assert "no longer waiting" in r.text  # a request is answered once
        assert (await row(env, "SELECT decided_by FROM persona_requests"))["decided_by"] == "ayman"


async def test_a_yes_gives_the_name_and_never_more_than_the_connector_has(tmp_path):
    async with env_with(tmp_path) as env, env.session(DOOR) as door:
        await ask(door)
        await ask(door, "keeper", "stays")
        await tap(env, "legion", "yes")
        await tap(env, "keeper", "keep")
        me = await ok(door, "whoami", persona="legion")
        mine = await ok(door, "whoami", persona="sage")
        assert (me["id"], me["tier"], me["parent_id"]) == ("legion", "public", DOOR)
        assert set(me["scopes"]) <= set(mine["scopes"])
        ends = await row(env, "SELECT expires_at FROM agents WHERE id='legion'")
        assert in_seconds(6 * 86400) < ends["expires_at"] <= in_seconds(7 * 86400)
        assert (await row(env, "SELECT expires_at FROM agents WHERE id='keeper'"))[
            "expires_at"
        ] is None
        assert (await ask(door))["named"] is True  # the name is there: no new request
        await sql(env, "UPDATE agents SET expires_at=? WHERE id='legion'", in_seconds(3600))
        await ok(door, "whoami", persona="legion")
        moved = await row(env, "SELECT expires_at FROM agents WHERE id='legion'")
        assert moved["expires_at"] > in_seconds(6 * 86400)  # a call moves the end on
        await ok(door, "whoami", persona="keeper")
        assert (await row(env, "SELECT expires_at FROM agents WHERE id='keeper'"))[
            "expires_at"
        ] is None


async def test_another_connector_can_neither_use_nor_ask_for_the_name(tmp_path):
    async with env_with(tmp_path) as env, env.session(DOOR) as door, env.session(OTHER) as other:
        await ask(door)
        assert "asked for already" in await refused(
            other, "register_self", name="legion", purpose="me too"
        )
        assert "reads like" in await refused(other, "register_self", name="sage", purpose="me")
        assert "reads like" in await refused(other, "register_self", name="peer", purpose="me")
        await tap(env, "legion", "keep")
        assert "another connector" in await refused(other, "whoami", persona="legion")
        assert "reads like" in await refused(
            other, "register_self", name="legion", purpose="me too"
        )
        assert await names.waiting(env.app.state.db) == []


async def test_a_no_holds_for_a_day(tmp_path):
    async with env_with(tmp_path) as env, env.session(DOOR) as door:
        await ask(door)
        await tap(env, "legion", "no")
        assert await row(env, "SELECT 1 FROM agents WHERE id='legion'") is None
        assert "said no" in await refused(door, "whoami", persona="legion")
        assert "Do not ask again today" in await refused(
            door, "register_self", name="legion", purpose="again"
        )
        await sql(env, "UPDATE persona_requests SET decided_at=?", in_seconds(-90000))
        assert (await ask(door))["waiting"] == "legion"


async def test_an_ended_name_does_nothing_and_comes_back_by_one_tap_as_the_same_agent(tmp_path):
    async with env_with(tmp_path) as env:
        db = env.app.state.db
        async with env.session(DOOR) as door, env.session("peer") as peer:
            await ask(door)
            await tap(env, "legion", "yes")
            await ok(door, "whoami", persona="legion")
            await sql(env, "UPDATE agents SET expires_at=? WHERE id='legion'", in_seconds(-60))
            said = await refused(door, "send", to_agent="peer", text="late", persona="legion")
            assert "ended after a week" in said and 'register_self(name="legion"' in said
            await reap_once(db, env.app.state.notifier)
            assert (await row(env, "SELECT revoked_at FROM agents WHERE id='legion'"))["revoked_at"]
            assert "ended after a week" in await refused(door, "whoami", persona="legion")
            shown = {k["id"]: k for k in await personas.listing(db)}["legion"]
            assert (shown["active"], shown["ended"]) == (False, True)
            bad, out = await call(peer, "send", to_agent="legion", text="are you there?")
            assert bad or "unreachable" in str(out) or "revoked" in str(out), (
                out
            )  # the sender is told
            assert (await ask(door))["waiting"] == "legion"
            assert "waits for Ayman" in await refused(door, "whoami", persona="legion")
            await tap(env, "legion", "yes")
            assert (await ok(door, "whoami", persona="legion"))["id"] == "legion"
            n = await row(env, "SELECT COUNT(*) AS n FROM personas WHERE agent_id='legion'")
            assert n["n"] == 1


async def test_a_name_the_owner_revoked_is_not_brought_back_without_him(tmp_path):
    async with env_with(tmp_path) as env, env.session(DOOR) as door:
        await personas.revoke(env.app.state.db, "ayman", "sage")
        assert "revoked" in await refused(door, "whoami", persona="sage")
        assert (await ask(door, "sage", "back again"))["waiting"] == "sage"
        assert "waits for Ayman" in await refused(door, "whoami", persona="sage")


async def test_three_wait_at_most_requests_lapse_and_ended_names_take_no_place(
    tmp_path, monkeypatch
):
    async with env_with(tmp_path) as env, env.session(DOOR) as door:
        for n in ("aa", "bb", "cc"):
            await ask(door, n, "x")
        assert "already wait" in await refused(door, "register_self", name="dd", purpose="x")
        await sql(env, "UPDATE persona_requests SET created_at=?", in_seconds(-8 * 86400))
        assert (await ask(door, "dd", "x"))["waiting"] == "dd"
        states = await row(env, "SELECT COUNT(*) AS n FROM persona_requests WHERE state='lapsed'")
        assert states["n"] == 3
        monkeypatch.setattr(personas, "MAX_PER_DOOR", 1)  # sage has the one place
        with pytest.raises(personas.PersonaError):
            await tap(env, "dd", "yes")
        assert [r["name"] for r in await names.waiting(env.app.state.db)] == ["dd"]
        await sql(env, "UPDATE agents SET expires_at=? WHERE id='sage'", in_seconds(-60))
        await tap(env, "dd", "yes")


async def test_off_writes_nothing_and_self_needs_no_tap(tmp_path):
    (tmp_path / "off").mkdir()
    async with env_with(tmp_path / "off", "off") as env, env.session(DOOR) as door:
        assert "only from Ayman" in await refused(door, "register_self", name="legion", purpose="x")
        assert "ask Ayman" in (await ok(door, "whoami"))["you"]
        await untouched(env)
        assert await names.waiting(env.app.state.db) == []
    (tmp_path / "self").mkdir()
    async with env_with(tmp_path / "self", "self") as env, env.session(DOOR) as door:
        assert (await ask(door))["named"] is True
        assert (await ok(door, "whoami", persona="legion"))["id"] == "legion"
        got = await row(env, "SELECT state, decided_by FROM persona_requests")
        assert (got["state"], got["decided_by"]) == ("yes", "hub:self")


async def test_the_request_is_a_row_on_home_that_takes_his_tap_and_rings_once(tmp_path):
    async with env_with(tmp_path) as env:
        db = env.app.state.db
        admin = (
            await create_permanent(
                db,
                None,
                id="ayman",
                kind="human",
                tier="owner",
                scopes=sorted(sc.ALL_SCOPES),
                allow_owner=True,
            )
        ).token
        async with env.session(DOOR) as door:
            await ask(door, "legion", "<b>sets</b> up")
        (row_,) = await home_next_view._name_rows(SimpleNamespace(db=db))  # type: ignore[arg-type]
        assert "legion" in row_["title"] and "if you do nothing it gets no name" in row_["who"]
        assert row_["chatname"]["purpose"].endswith("up") and row_["sent"]
        attention.configure(
            True, 8, "23:00-07:00", "America/Chicago"
        )  # off in a test hub; the loop runs only when on
        try:
            for _ in range(2):
                await attention.collect(db, env.app.state.notifier)
        finally:
            attention.configure(False, 8, "23:00-07:00", "America/Chicago")
        rang = await db.fetchall(
            "SELECT subject_key FROM attention_items WHERE subject_key LIKE 'chatname:%'"
        )
        assert [r["subject_key"] for r in rang] == [row_["key"]]
        base = "http://127.0.0.1:8700"
        env.app.state.settings.board = "shadow"  # the new Home is there
        web = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=env.app, client=("127.0.0.1", 5)), base_url=base
        )
        form = {"request_id": row_["chatname"]["id"], "answer": "keep"}
        hx = {"HX-Request": "true"}
        async with web:
            assert (
                await web.post("/dashboard/home-next/chat-name", data=form, headers=hx)
            ).status_code != 200
            assert (await web.post("/dashboard/login", data={"token": admin})).status_code == 303
            assert (await web.post("/dashboard/home-next/chat-name", data=form)).status_code == 403
            panel = await web.get(f"/dashboard/home-next/ask/{row_['key']}", headers=hx)
            assert panel.status_code == 200 and "Yes, for now" in panel.text, panel.text
            assert (
                "&lt;b&gt;" in panel.text and "<b>sets</b>" not in panel.text
            )  # the chat's words stay words
            phone = await web.get("/dashboard/home-next/phone", headers=hx)
            assert row_["key"] in phone.text and "One needs you" in phone.text, phone.text
            card = await web.get(f"/dashboard/home-next/card/{row_['key']}", headers=hx)  # a phone
            assert card.status_code == 200 and "&lt;b&gt;sets" in card.text, card.text
            assert [card.text.count(f'value="{x}"') for x in ("yes", "keep", "no")] == [1, 1, 1]
            done = await web.post("/dashboard/home-next/chat-name", data=form, headers=hx)
            assert done.status_code == 200 and "has its name now" in done.text, done.text
            late = await web.post(
                "/dashboard/home-next/chat-name", data=form, headers=hx | {"x-home-card": "x"}
            )
            assert late.status_code == 409 and late.headers["HX-Retarget"] == "#ph-card"
            assert "no longer waiting" in late.text
        assert (await row(env, "SELECT state FROM persona_requests"))["state"] == "keep"
        assert await home_next_view._name_rows(SimpleNamespace(db=db)) == []  # type: ignore[arg-type]


async def test_field_notes_keep_names_never_values_and_end_after_a_week(tmp_path):
    async def noted() -> str:
        return (await row(env, "SELECT value FROM hub_state WHERE key=?", fields.KEY))["value"]

    async with env_with(tmp_path) as env, env.session(DOOR) as door:
        await ok(door, "whoami")
        await door.call_tool("whoami", {}, meta={"openai/session": "secret-chat-id"})
        record = json.loads(await noted())["kinds"]["claude_app"]
        assert record["meta"]["openai/session"] == 1 and record["calls"] >= 2
        assert "authorization" in record["headers"]
        text = await noted()
        assert "secret-chat-id" not in text and "Bearer" not in text and "ahp_" not in text

        old = json.dumps(json.loads(text) | {"since": in_seconds(-8 * 86400)})
        await sql(env, "UPDATE hub_state SET value=? WHERE key=?", old, fields.KEY)
        await ok(door, "whoami")
        assert await noted() == old


async def test_of_two_taps_at_once_only_one_answers(tmp_path):
    async with env_with(tmp_path) as env, env.session(DOOR) as door:
        await ask(door)
        db = env.app.state.db
        [wanted] = await names.waiting(db)
        got = await asyncio.gather(
            names.decide(db, "ayman", wanted["id"], "yes"),
            names.decide(db, "ayman", wanted["id"], "no"),
            return_exceptions=True,
        )
        [won] = [g for g in got if isinstance(g, dict)]
        state = (await row(env, "SELECT state FROM persona_requests WHERE id=?", wanted["id"]))[
            "state"
        ]
        made = await row(env, "SELECT 1 FROM personas WHERE agent_id='legion'")
        assert state == won["answer"] and bool(made) == (won["answer"] != "no")


async def test_a_yes_that_cannot_make_the_name_leaves_the_request_waiting(tmp_path):
    async with env_with(tmp_path) as env, env.session(DOOR) as door:
        await ask(door)
        db = env.app.state.db
        [wanted] = await names.waiting(db)
        await env.agent("legion")  # the name was taken while the request waited
        with pytest.raises((personas.PersonaError, AgentError)):
            await names.decide(db, "ayman", wanted["id"], "yes")
        assert [r["name"] for r in await names.waiting(db)] == ["legion"]


HIM = AuthContext("ayman", "human", "owner", "permanent", None, frozenset({"admin"}), "t0")


async def test_a_name_given_for_now_is_not_offered_as_a_speaker_and_cannot_be_saved(tmp_path):
    async with env_with(tmp_path) as env, env.session(DOOR) as door:
        await ask(door)
        await tap(env, "legion", "yes")
        db = env.app.state.db
        assert "legion" not in await trust.candidates(db)
        with pytest.raises(HubError) as refusal:
            await trust.set_speakers(db, HIM, ["legion"])
        assert refusal.value.status_code == 422 and await trust.speakers(db) == []


async def test_a_kept_name_may_be_offered_as_a_speaker(tmp_path):
    async with env_with(tmp_path) as env, env.session(DOOR) as door:
        await ask(door)
        await tap(env, "legion", "keep")
        db = env.app.state.db
        assert "legion" in await trust.candidates(db)
        assert await trust.set_speakers(db, HIM, ["legion"]) == ["legion"]


async def test_an_ended_name_leaves_the_speakers_and_does_not_come_back_as_one(tmp_path):
    async with env_with(tmp_path) as env, env.session(DOOR) as door:
        await ask(door)
        await tap(env, "legion", "keep")
        db = env.app.state.db
        await trust.set_speakers(db, HIM, ["legion", "sage"])
        await sql(env, "UPDATE agents SET expires_at=? WHERE id='legion'", in_seconds(-60))
        assert "legion" not in await trust.candidates(db)
        assert await trust.speakers(db) == ["sage"]
        await ask(door)
        await tap(env, "legion", "yes")
        assert await trust.speakers(db) == ["sage"]
        stored = await row(env, "SELECT value FROM hub_state WHERE key=?", trust.SPEAKERS_KEY)
        assert json.loads(stored["value"]) == ["sage"]


async def rooms_of(env: Env, agent: str) -> list[str]:
    rows = await env.app.state.db.fetchall(
        "SELECT m.room_id FROM members m JOIN rooms r ON r.id=m.room_id WHERE m.agent_id=? AND r.kind='channel' ORDER BY 1",
        (agent,),
    )
    return [r["room_id"] for r in rows]


async def test_a_name_that_comes_back_is_reached_again_and_is_in_the_rooms_of_a_new_one(tmp_path):
    async with env_with(tmp_path) as env, env.session(DOOR) as door:
        db = env.app.state.db
        await env.agent("stranger")
        await ask(door)
        await tap(env, "legion", "yes")
        new_rooms = await rooms_of(env, "legion")
        assert new_rooms
        await sql(env, "UPDATE agents SET expires_at=? WHERE id='legion'", in_seconds(-60))
        await reap_once(db, env.app.state.notifier)
        assert await rooms_of(env, "legion") == []

        await ask(door)
        [wanted] = await names.waiting(db)
        assert wanted["used_before"].startswith("used before, until ")
        await tap(env, "legion", "yes")
        assert await rooms_of(env, "legion") == new_rooms
        async with env.session("stranger") as stranger:
            await ok(stranger, "send", to_agent="legion", text="are you back?")
            assert "are you back?" in json.dumps(await ok(door, "read_inbox", persona="legion"))
            await ok(door, "send", persona="legion", to_agent="stranger", text="yes, back")
            assert "yes, back" in json.dumps(await ok(stranger, "read_inbox"))


async def test_self_never_brings_back_a_name_he_took_away(tmp_path):
    async with env_with(tmp_path, "self") as env, env.session(DOOR) as door:
        db = env.app.state.db
        assert (await ask(door))["named"] is True
        await personas.revoke(db, "ayman", "legion")
        got = await ask(door)
        assert got["named"] is False and got["waiting"] == "legion"
        assert (await row(env, "SELECT revoked_at FROM agents WHERE id='legion'"))["revoked_at"]
        assert "used before" in (await names.waiting(db))[0]["used_before"]


async def test_self_brings_back_a_name_that_ended_by_itself(tmp_path):
    async with env_with(tmp_path, "self") as env, env.session(DOOR) as door:
        await ask(door)
        await sql(env, "UPDATE agents SET expires_at=? WHERE id='legion'", in_seconds(-60))
        await reap_once(env.app.state.db, env.app.state.notifier)
        assert (await ask(door))["named"] is True


async def test_one_connector_asks_for_six_names_a_day_at_most(tmp_path):
    async with env_with(tmp_path) as env, env.session(DOOR) as door:
        for i in range(names.PER_DAY):
            await ask(door, f"name-{i}")
            await tap(env, f"name-{i}", "no")
        assert "429" in await refused(door, "register_self", name="one-more", purpose="again")
        assert await names.waiting(env.app.state.db) == []


async def test_a_call_never_moves_the_end_of_a_name_that_has_ended(tmp_path):
    async with env_with(tmp_path) as env, env.session(DOOR) as door:
        await ask(door)
        await tap(env, "legion", "yes")
        gone = in_seconds(-60)  # it ran out between being let in and being counted
        await sql(env, "UPDATE agents SET expires_at=? WHERE id='legion'", gone)
        await personas.touch(env.app.state.db, "legion")
        assert (await row(env, "SELECT expires_at FROM agents WHERE id='legion'"))[
            "expires_at"
        ] == gone


async def test_a_name_he_makes_by_hand_answers_the_request_and_a_late_yes_changes_nothing(tmp_path):
    async with env_with(tmp_path) as env, env.session(DOOR) as door:
        await ask(door, "legion", "the words of the chat")
        db = env.app.state.db
        [wanted] = await names.waiting(db)
        await personas.create(db, "ayman", "legion", DOOR, "his own words")
        assert await names.waiting(db) == []
        his = "SELECT purpose, expires_at FROM agents WHERE id='legion'"
        with pytest.raises(personas.PersonaError):
            await names.decide(db, "ayman", wanted["id"], "yes")
        # and also when a request is still open all the same: a name in use is never rewritten
        await sql(env, "UPDATE persona_requests SET state='waiting' WHERE id=?", wanted["id"])
        with pytest.raises(personas.PersonaError) as refusal:
            await names.decide(db, "ayman", wanted["id"], "yes")
        assert refusal.value.code == "name_alive"
        got = await row(env, his)
        assert (got["purpose"], got["expires_at"]) == ("his own words", None)
