"""Track 3, the rough edges of joining: a chat's own words are called its own, it is still labelled a persona, and a session
whose name the hub made up can give itself one to be shown by."""

from __future__ import annotations

from tests.mcp.conftest import Env, with_env
from tests.mcp.test_persona_requests import DOOR, ask, env_with, tap
from tests.mcp.test_personas import call, ok


async def test_a_chat_reads_its_own_words_and_is_labelled_a_persona(tmp_path):
    async with env_with(tmp_path) as env, env.session(DOOR) as door:
        await ask(door, "legion", "sets up the laptop")
        await tap(env, "legion", "yes")
        got = await ok(door, "whoami", persona="legion")
        me = got["about_me"]
        assert me["name"].startswith(f"legion · persona of {DOOR}")  # CLAUDE.md: always labelled
        assert (me["purpose"], me["purpose_from"]) == ("sets up the laptop", "your own words")
        assert f"legion · persona of {DOOR}" in got["start"]["reach"]
        # one the owner added by hand: those words are his
        added = (await ok(door, "whoami", persona="sage"))["about_me"]
        assert added.get("purpose_from", "written for you") == "written for you"


@with_env
async def test_a_session_with_a_made_up_name_can_give_itself_one(env: Env):
    await env.agent("cc-mini-demo-1")
    await env.agent("standing")
    async with env.app.state.db.write() as c:
        await c.execute("UPDATE agents SET lifecycle='session' WHERE id='cc-mini-demo-1'")
    async with env.session("cc-mini-demo-1") as s:
        await ok(s, "register_self", name="demo helper", purpose="helps with the demo")
        me = (await ok(s, "whoami"))["about_me"]
        assert me["name"] == "demo helper (cc-mini-demo-1)"
        bad, why = await call(s, "register_self", name="standing")
        assert bad and "another agent" in str(why), why
    async with env.session("standing") as s:  # a permanent agent's name is the owner's to give
        await ok(s, "register_self", name="something else", purpose="stands")
        assert (await ok(s, "whoami"))["about_me"]["name"] == "standing"
