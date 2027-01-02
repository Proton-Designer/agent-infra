"""CHAT-TIES (item 32 D): a chat recognised by the session field its app sends. Only a hash is kept; nothing is recognised unless
the app is `on`; two names on one id recognise nobody. In-process hub, made-up values."""

from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from hub.agents import chat_ties as ties
from hub.agents import personas
from hub.auth.deps import AuthContext
from hub.auth.tokens import in_seconds
from hub.mcp import keyed
from tests.mcp.conftest import Env, parse
from tests.mcp.test_persona_requests import env_with, sql, tap
from tests.mcp.test_personas import DOOR, OTHER, make

FIELD = "com.anthropic/session"
ON = "claude_app=on"
SECRET = "raw-session-value-7Q2x"
SECOND_DOOR = "oauth-claude-ai-dddd"


@asynccontextmanager
async def hub_with(tmp_path, monkeypatch, setting: str | None = None):
    if setting is None:
        monkeypatch.delenv("HUB_CHAT_TIES", raising=False)
    else:
        monkeypatch.setenv("HUB_CHAT_TIES", setting)
    try:
        async with env_with(tmp_path) as env:
            await make(env, "legion", DOOR)
            yield env
    finally:
        ties.configure("")


async def run(s: Any, tool: str, sid: Any = SECRET, field: str = FIELD, /, **args: Any) -> Any:
    r = await s.call_tool(tool, args, meta=None if sid is None else {field: sid})
    out = parse(r)
    assert not r.is_error, (tool, out)
    return out


async def me(s: Any, sid: Any = SECRET, field: str = FIELD, /, **args: Any) -> str:
    """Who whoami says this call is."""
    got = await run(s, "whoami", sid, field, **args)
    return got.get("id") or got["connector_id"]


async def rows(env: Env) -> list[Any]:
    return await env.app.state.db.fetchall("SELECT * FROM chat_ties ORDER BY first_seen")


async def counts(env: Env, kind: str = "claude_app") -> dict[str, int]:
    got = await env.app.state.db.fetchone("SELECT value FROM hub_state WHERE key=?", (ties.KEY,))
    return json.loads(got["value"])["kinds"].get(kind, {}) if got else {}


async def test_watch_notes_and_changes_no_answer(tmp_path, monkeypatch):
    async with hub_with(tmp_path, monkeypatch) as env, env.session(DOOR) as door:
        named = await run(door, "whoami", persona="sage")
        assert "how_named" not in named and "recognised" not in named["persona_note"]
        after = await run(door, "whoami")  # the same id, naming nobody
        plain = await run(door, "whoami", None)  # an app that sends no id: as before this existed
        assert after == plain and after["connector_id"] == DOOR
        [row] = await rows(env)
        assert (row["agent_id"], row["door_id"], row["mixed"], row["calls"]) == ("sage", DOOR, 0, 2)
        assert await counts(env) == {"with": 2, "without": 1, "would": 1, "recognised": 0}


async def test_on_recognises_the_one_name_and_a_passed_name_wins(tmp_path, monkeypatch):
    async with hub_with(tmp_path, monkeypatch, ON) as env, env.session(DOOR) as door:
        assert await me(door) == DOOR  # nothing is known of this conversation yet
        named = await run(door, "whoami", persona="sage")
        assert named["how_named"] == ties.BY_NAME
        got = await run(door, "whoami")
        assert got["id"] == "sage" and got["how_named"] == ties.BY_ID and got["tier"] == "public"
        assert got["parent_id"] == DOOR and "recognised as `sage`" in got["persona_note"]
        assert "without persona" not in got["persona_note"]
        sent = await run(door, "send", to_agent="peer", text="hello")
        said = await env.app.state.db.fetchone(
            "SELECT sender_id FROM messages WHERE id=?", (sent["id"],)
        )
        assert said["sender_id"] == "sage" and "warning" not in sent
        assert (await counts(env))["recognised"] == 2
        # another id, and no id at all: the connector, as today
        assert await me(door, "another-conversation") == DOOR
        assert await me(door, None) == DOOR
        # a name the chat passes always wins, and makes the id two names'
        assert await me(door, persona="legion") == "legion"
        assert await me(door) == DOOR


async def test_two_names_on_one_id_recognise_nobody_for_good(tmp_path, monkeypatch):
    async with hub_with(tmp_path, monkeypatch, ON) as env, env.session(DOOR) as door:
        await me(door, persona="sage")
        await me(door, persona="legion")
        assert await me(door) == DOOR
        await me(door, persona="sage")
        assert await me(door) == DOOR
        [row] = await rows(env)
        assert row["mixed"] == 1
        await sql(env, "UPDATE chat_ties SET last_seen=?", in_seconds(-ties.KEEP_S - 60))
        await me(
            door, "a-new-id", persona="sage"
        )  # a new id: the old ones are swept, a mixed one stays
        assert [r["mixed"] for r in await rows(env)] == [1, 0]
        await me(door, persona="sage")
        assert await me(door) == DOOR


async def test_the_id_of_another_connector_recognises_nobody(tmp_path, monkeypatch):
    async with hub_with(tmp_path, monkeypatch, ON) as env:
        await env.agent(SECOND_DOOR, kind="claude_app", tier="public")
        await make(env, "elsewhere", SECOND_DOOR)
        async with env.session(SECOND_DOOR) as second, env.session(DOOR) as door:
            await me(second, persona="elsewhere")
            assert await me(second) == "elsewhere"
            assert await me(door) == DOOR
        # the same value is another hash on another connector: each row is its own connector's
        got = {r["door_id"]: (r["agent_id"], r["mixed"]) for r in await rows(env)}
        assert got == {SECOND_DOOR: ("elsewhere", 0), DOOR: (None, 0)}
        assert len({r["hash"] for r in await rows(env)}) == 2


async def test_a_connection_that_is_not_shared_is_never_touched(tmp_path, monkeypatch):
    async with hub_with(tmp_path, monkeypatch, ON) as env:
        await env.agent("own-app", kind="claude_app", tier="public")
        await sql(
            env,
            "INSERT INTO cloud_slots(slug, display_name, kind, agent_id, created_at) VALUES ('own', 'Own', 'claude_app', 'own-app', 't')",
        )

        def auth(agent: str, **more: Any) -> AuthContext:
            base: dict[str, Any] = {"agent_id": agent, "kind": "claude_app", "tier": "public", "lifecycle": "permanent",
                                    "parent_id": None, "scopes": frozenset(), "token_id": "t", "audience": None}  # fmt: skip
            return AuthContext(**{**base, **more})

        ctx = SimpleNamespace(request_context=SimpleNamespace(meta={FIELD: SECRET}))
        state = env.app.state
        assert await keyed._tie(ctx, state, auth("own-app", audience="https://h/a/own/mcp")) is None  # type: ignore[arg-type]
        assert await keyed._tie(ctx, state, auth("peer", tier="local", kind="claude_code")) is None  # type: ignore[arg-type]
        assert await keyed._tie(ctx, state, auth(DOOR)) is not None  # type: ignore[arg-type]
        async with env.session("peer") as local:
            await run(local, "whoami")
        assert await rows(env) == []


async def test_a_name_that_ended_or_was_revoked_is_not_recognised(tmp_path, monkeypatch):
    async with hub_with(tmp_path, monkeypatch, ON) as env, env.session(DOOR) as door:
        await me(door, persona="sage")
        await me(door, "second-id", persona="legion")
        assert (await me(door), await me(door, "second-id")) == ("sage", "legion")
        await sql(env, "UPDATE agents SET expires_at=? WHERE id='sage'", in_seconds(-60))
        await personas.revoke(env.app.state.db, "ayman", "legion")
        assert (await me(door), await me(door, "second-id")) == (DOOR, DOOR)


async def test_an_id_unseen_for_thirty_days_recognises_nobody(tmp_path, monkeypatch):
    async with hub_with(tmp_path, monkeypatch, ON) as env, env.session(DOOR) as door:
        await me(door, persona="sage")
        await sql(env, "UPDATE chat_ties SET last_seen=?", in_seconds(-ties.KEEP_S - 60))
        assert await me(door) == DOOR
        [row] = await rows(env)  # forgotten and started over, with no name
        assert row["agent_id"] is None


async def ask_and_yes(env: Env, session: Any, sid: str, name: str = "scribe") -> None:
    got = await run(session, "register_self", sid, name=name, purpose="keeps notes")
    assert got["waiting"] == name, got
    await tap(env, name, "yes")


@pytest.mark.parametrize("noted", ["on", "watch"])
@pytest.mark.parametrize("gone", ["revoked", "ran out"])
async def test_a_name_given_again_forgets_the_chat_that_had_it(tmp_path, monkeypatch, gone, noted):
    async with (
        hub_with(tmp_path, monkeypatch, ON if noted == "on" else None) as env,
        env.session(DOOR) as door,
    ):
        await ask_and_yes(env, door, "first-chat")
        assert await me(door, "first-chat", persona="scribe") == "scribe"
        if gone == "revoked":
            await personas.revoke(env.app.state.db, "ayman", "scribe")
        else:
            await sql(env, "UPDATE agents SET expires_at=? WHERE id='scribe'", in_seconds(-60))
        await ask_and_yes(env, door, "second-chat")
        ties.configure(ON)
        assert await me(door, "first-chat") == DOOR  # not the new chat's mail
        assert await me(door, "second-chat") == "scribe"


async def test_the_same_chat_that_asks_again_after_its_name_ran_out_is_recognised(
    tmp_path, monkeypatch
):
    async with hub_with(tmp_path, monkeypatch, ON) as env, env.session(DOOR) as door:
        await ask_and_yes(env, door, "first-chat")
        await sql(env, "UPDATE agents SET expires_at=? WHERE id='scribe'", in_seconds(-60))
        assert await me(door, "first-chat") == DOOR
        await ask_and_yes(env, door, "first-chat")
        assert await me(door, "first-chat") == "scribe"


async def test_a_name_taken_away_forgets_its_ids_at_once_and_keeps_the_mixed_ones(
    tmp_path, monkeypatch
):
    async with hub_with(tmp_path, monkeypatch, ON) as env, env.session(DOOR) as door:
        await me(door, "only-sage", persona="sage")
        await me(door, "only-legion", persona="legion")
        await me(door, "both", persona="sage")
        await me(door, "both", persona="legion")
        await personas.revoke(env.app.state.db, "ayman", "sage")
        left = [(r["agent_id"], r["mixed"]) for r in await rows(env)]
        assert sorted(left) == [
            ("legion", 0),
            ("sage", 1),
        ]  # the mixed one was seen with sage first


async def test_while_the_clock_guard_holds_nothing_goes_by_age_and_an_old_id_recognises_nobody(
    tmp_path, monkeypatch
):
    async def holding() -> bool:
        return True

    async with hub_with(tmp_path, monkeypatch, ON) as env, env.session(DOOR) as door:
        await me(door, "first-chat", persona="sage")
        await sql(env, "UPDATE chat_ties SET last_seen='2000-01-01T00:00:00.000Z'")
        monkeypatch.setattr(ties.clockguard, "holds", holding)
        await me(
            door, "first-chat", persona="sage"
        )  # its own old row: kept, and not made young again
        await me(door, "second-chat", persona="legion")  # a new id: nothing is swept
        assert [r["agent_id"] for r in await rows(env)] == ["sage", "legion"]
        assert (await rows(env))[0]["last_seen"] == "2000-01-01T00:00:00.000Z"
        assert await me(door, "first-chat") == DOOR


async def test_a_tie_that_cannot_be_written_costs_neither_the_yes_nor_its_record(
    tmp_path, monkeypatch
):
    async def broken(*_a: Any) -> None:
        raise RuntimeError("no room")

    async with hub_with(tmp_path, monkeypatch, ON) as env, env.session(DOOR) as door:
        monkeypatch.setattr(ties, "bind", broken)
        await ask_and_yes(env, door, "first-chat")
        assert await me(door, "first-chat", persona="scribe") == "scribe"
        got = await env.app.state.db.fetchone(
            "SELECT COUNT(*) AS n FROM audit_log WHERE action='persona.request_yes'"
        )
        assert got["n"] == 1


@pytest.mark.parametrize("value", [None, "", "x" * 10_000, 7, {"id": "a"}, ["a"]])
async def test_a_missing_or_unusable_value_is_as_today(tmp_path, monkeypatch, value):
    async with hub_with(tmp_path, monkeypatch, ON) as env, env.session(DOOR) as door:
        assert await me(door, value, persona="sage") == "sage"
        assert await me(door, value) == DOOR
        assert await rows(env) == []
        assert await counts(env) == {"with": 0, "without": 2, "would": 0, "recognised": 0}


async def test_a_name_given_on_request_is_recognised_where_on(tmp_path, monkeypatch):
    async with hub_with(tmp_path, monkeypatch, ON) as env, env.session(DOOR) as door:
        asked = await run(door, "register_self", name="scribe", purpose="keeps notes")
        assert asked["waiting"] == "scribe"
        assert await me(door) == DOOR  # a request is no right
        await tap(env, "scribe", "yes")
        assert await me(door) == "scribe"
        [row] = await rows(env)
        assert row["agent_id"] == "scribe"
        # recognised, and asking for ANOTHER name: that is a request for Ayman, and after his yes the id is two names'
        other = await run(door, "register_self", name="tailor", purpose="mends things")
        assert other["waiting"] == "tailor"
        await tap(env, "tailor", "keep")
        assert await me(door) == DOOR


async def test_watch_keeps_the_request_id_and_recognises_nobody(tmp_path, monkeypatch):
    async with hub_with(tmp_path, monkeypatch) as env, env.session(DOOR) as door:
        await run(door, "register_self", name="scribe", purpose="keeps notes")
        await tap(env, "scribe", "yes")
        assert await me(door) == DOOR
        assert (await counts(env))["would"] == 1


async def test_off_notes_nothing(tmp_path, monkeypatch):
    async with hub_with(tmp_path, monkeypatch, "claude_app=off") as env, env.session(DOOR) as door:
        await me(door, persona="sage")
        assert await me(door) == DOOR
        assert await rows(env) == [] and await counts(env) == {}


async def test_the_value_is_in_no_table_log_or_answer(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    async with hub_with(tmp_path, monkeypatch, ON) as env, env.session(DOOR) as door:
        answers = [
            await run(door, "whoami", persona="sage"),
            await run(door, "whoami"),
            await run(door, "briefing"),
            await run(door, "read_inbox"),
            await run(door, "register_self", name="scribe", purpose="keeps notes"),
        ]
        await tap(env, "scribe", "yes")
        db = env.app.state.db
        tables = await db.fetchall("SELECT name FROM sqlite_master WHERE type='table'")
        kept = ""
        for t in tables:
            kept += repr([dict(r) for r in await db.fetchall(f'SELECT * FROM "{t["name"]}"')])  # noqa: S608
        assert (
            SECRET not in kept and SECRET not in json.dumps(answers) and SECRET not in caplog.text
        )
        assert (await rows(env))[0]["hash"] != SECRET
        reading = sqlite3.connect(f"file:{tmp_path / 'hub.db'}?mode=ro", uri=True)
        try:
            said = ties.report(reading)
        finally:
            reading.close()
        assert "claude_app: " in said and "1 different ids" in said and "chatgpt: 0 calls" in said
        assert (
            SECRET not in said and (await rows(env))[0]["hash"] not in said and "sage" not in said
        )


async def test_each_app_has_its_own_field_and_setting(tmp_path, monkeypatch):
    async with hub_with(tmp_path, monkeypatch, "claude_app=on,chatgpt=watch") as env:
        async with env.session(OTHER) as chatgpt:
            await me(chatgpt, SECRET, "openai/session", persona="other-one")
            assert await me(chatgpt, SECRET, "openai/session") == OTHER  # watched only
            await me(chatgpt, "x", FIELD)  # Claude's field from ChatGPT is no id of its
        assert [r["kind"] for r in await rows(env)] == ["chatgpt"]


def test_a_typo_never_switches_recognising_on():
    try:
        for setting, claude in (("", "watch"), ("claude_app=on", "on"), ("claude_app=On ", "on"), ("claude_app=yes", "off"),
                                ("claude_app", "off"), ("chatgpt=on", "watch"), ("nobody=on", "watch")):  # fmt: skip
            ties.configure(setting)
            assert ties._modes["claude_app"] == claude, setting
    finally:
        ties.configure("")
