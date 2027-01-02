"""Item 32 C: one call at the start says who you are, what waits, where the Brain is, how others reach you and what to do next."""

from __future__ import annotations

import json

import httpx2

from hub.agents import personas_requests as names
from hub.delivery.reaper import reap_once
from hub.oauth import slots
from tests.mcp.conftest import Env
from tests.mcp.test_about_me import add_order, add_team
from tests.mcp.test_persona_requests import DOOR, ask, env_with, row, sql, tap
from tests.mcp.test_personas import call, ok

LIMIT = 1500  # characters more than before, all of it


async def start_brief(env: Env, who: str) -> str:
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=env.app), base_url="http://127.0.0.1:8700",
        headers={"authorization": f"Bearer {env.tokens[who]}"},
    ) as c:  # fmt: skip
        return (await c.get("/v1/agents/me/start-brief")).json()["text"]


async def test_every_kind_of_agent_gets_its_sheet_in_one_call(tmp_path):
    async with env_with(tmp_path) as env, env.session(DOOR) as door:
        db = env.app.state.db
        # a chat with no name yet: nothing calls the shared identity "you", and it is not pushed to ask for a name
        got = await ok(door, "whoami")
        assert "about_me" not in got
        assert (
            got["start"]["next_step"].startswith("Do what your user asks. A name only")
            and "every chat" in got["start"]["waiting"]
            and "for you" not in got["start"]["waiting"]
        )

        await ask(door, "legion")
        await tap(env, "legion", "yes")
        await ask(door, "scribe")
        await tap(env, "scribe", "keep")
        for_now = (await ok(door, "whoami", persona="legion"))["start"]
        kept = (await ok(door, "whoami", persona="scribe"))["start"]
        assert for_now["ends"].startswith("This name is for now: it ends ") and "ends" not in kept
        assert for_now["reach"].startswith("Others are told") and "Brain" in for_now["brain"]

        await env.agent("solo")
        await env.agent("member")
        await add_team(db, "member")
        await add_order(db, "01SOLOORDER0000000000000000", "solo")
        async with env.session("solo") as solo, env.session("member") as member:
            await ok(member, "send", to_agent="solo", text="a body nobody else may read")
            mine = await ok(solo, "whoami")
            assert mine["start"]["waiting"].startswith("1 for you")
            assert mine["start"]["next_step"] == "Read what waits with read_inbox."
            assert mine["about_me"]["orders"]
            theirs = await ok(member, "whoami")
            assert theirs["start"]["next_step"] == "Do what your user asks."
            # briefing already lists what waits: not twice
            brief = await ok(solo, "briefing")
            assert (
                "waiting" not in brief["start"]
                and brief["start"]["brain"] == mine["start"]["brain"]
            )
            for sheet in (got["start"], for_now, kept, mine["start"], theirs["start"]):
                assert len(json.dumps(sheet)) < LIMIT
                assert "a body nobody" not in json.dumps(sheet)


async def test_the_text_for_a_session_outside_a_team(tmp_path):
    async with env_with(tmp_path) as env:
        await env.agent("solo")
        await env.agent("member")
        await add_team(env.app.state.db, "member")
        await add_order(env.app.state.db, "01SOLOORDER0000000000000000", "solo")
        text = await start_brief(env, "solo")
        assert text.startswith("Your start sheet") and 'Order: "order ' in text
        assert "Brain" in text and "Others are told" in text
        assert await start_brief(env, "member") == ""


async def test_an_address_of_its_own_ends_the_end_date(tmp_path):
    async with env_with(tmp_path) as env, env.session(DOOR) as door:
        await ask(door)
        await tap(env, "legion", "yes")
        assert (await row(env, "SELECT expires_at FROM agents WHERE id='legion'"))["expires_at"]
        await slots.create_for(env.app.state.db, "ayman", "legion")
        assert (await row(env, "SELECT expires_at FROM agents WHERE id='legion'"))[
            "expires_at"
        ] is None


async def test_what_an_ended_name_did_not_read_is_not_handed_to_the_shared_inbox_and_the_sender_is_told_once(
    tmp_path,
):
    async with env_with(tmp_path) as env, env.session(DOOR) as door:
        db = env.app.state.db
        await env.agent("stranger")
        await ask(door)
        await tap(env, "legion", "yes")
        async with env.session("stranger") as stranger:
            await ok(stranger, "send", to_agent="legion", text="only for legion, one")
            await ok(stranger, "send", to_agent="legion", text="only for legion, two")
            await sql(
                env, "UPDATE agents SET expires_at=? WHERE id='legion'", "2000-01-01T00:00:00.000Z"
            )
            await reap_once(db, env.app.state.notifier)
            told = json.dumps(await ok(stranger, "read_inbox"))
            assert "did not read your 2 messages" in told and told.count("Gone, not read") == 1
        shared = await call(door, "read_inbox")
        assert "only for legion" not in json.dumps(shared)
        await reap_once(db, env.app.state.notifier)
        assert (
            await row(env, "SELECT COUNT(*) AS n FROM messages WHERE body LIKE 'Gone, not read%'")
        )["n"] == 1
        assert names.on()


async def test_the_next_step_follows_what_really_waits(tmp_path):
    async with env_with(tmp_path) as env:
        await env.agent("solo")
        await env.agent("other")
        async with env.session("solo") as solo, env.session("other") as other:
            await ok(other, "send", to_agent="solo", text="hello")
            # briefing lists the message and says to read it, as whoami does
            assert (await ok(solo, "briefing"))["start"][
                "next_step"
            ] == "Read what waits with read_inbox."
            await ok(solo, "read_inbox")
            card = await ok(other, "post_task", title="a card", spec="do it", to_agent="solo")
            await ok(solo, "claim_task", message_id=card.get("message_id") or card.get("id"))
            await ok(solo, "read_inbox")
            me = (await ok(solo, "whoami"))["start"]
            # its own working card is "for you" in the briefing's count, and read_inbox has nothing: go on with it
            assert me["next_step"] == "Go on with your open card."
            assert me["waiting"].endswith(". Open cards: 1.")
            assert (await ok(solo, "briefing"))["start"]["next_step"] == me["next_step"]
