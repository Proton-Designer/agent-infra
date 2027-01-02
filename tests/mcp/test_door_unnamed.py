"""DOOR-ID-NEUTRAL: a chat that names no persona never reads an agent's name as its own; a connector's id may not contain one; a
door can be given a neutral id and the old one still reaches it."""

from __future__ import annotations

import asyncio
import contextlib
import re
from collections.abc import AsyncIterator
from typing import Any

import pytest

from hub.agents import alias, personas
from hub.agents.rename import ID_COLUMNS, ID_NAMES, rename
from hub.agents.service import AgentError
from hub.oauth import slots
from tests.mcp.conftest import Env, open_env
from tests.mcp.test_personas import make, ok

OLD, NEW = "cloud-sage", "claude-chats-2"
VENDORS = [
    ("claude_app", "Claude"),
    ("chatgpt", "ChatGPT"),
    ("gemini", "Gemini"),
    ("perplexity", "Perplexity"),
]


@contextlib.asynccontextmanager
async def env_with(tmp_path, door: str = OLD, kind: str = "claude_app") -> AsyncIterator[Env]:
    with pytest.MonkeyPatch.context() as m:
        m.setenv("HUB_CHAT_KEYS", "1")
        try:
            async with open_env(tmp_path) as env:
                await env.agent(door, kind=kind, tier="public")
                await env.agent("peer")
                await make(env, "sage", door)  # the door is older than the name, as on the live hub
                yield env
        finally:
            personas.configure(False)


def first(result: dict[str, Any]) -> str:
    key = next(iter(result))
    assert key == "you", list(result)
    return result[key]


@pytest.mark.parametrize("kind,vendor", VENDORS)
async def test_an_unnamed_chat_is_told_first_that_it_is_nobody(tmp_path, kind, vendor):
    async with env_with(tmp_path, "shared-door", kind) as env:
        async with env.session("shared-door") as s:
            for tool in ("whoami", "briefing", "read_inbox", "list_agents"):
                line = first(await ok(s, tool))
                assert line.startswith(
                    f"You are an unnamed chat on a shared {vendor} connector."
                ), line
                assert (
                    "register_self(name=" in line
                    and "sage" not in line
                    and "shared-door" not in line
                )
            me = await ok(s, "whoami")
            assert me["connector_id"] == "shared-door" and "id" not in me
            named = await ok(s, "whoami", persona="sage")
            assert named["id"] == "sage" and "you" not in named
            for tool in ("briefing", "read_inbox", "list_agents"):
                assert "you" not in await ok(s, tool, persona="sage")


async def test_the_account_number_is_said_and_the_door_s_name_is_not(tmp_path):
    async with env_with(tmp_path) as env:
        async with env.app.state.db.write() as c:
            await c.execute(
                "UPDATE agents SET display_name='Claude chats · account 2 (unnamed)' WHERE id=?",
                (OLD,),
            )
        async with env.session(OLD) as s:
            line = first(await ok(s, "whoami"))
            assert (
                line.startswith("You are an unnamed chat on Claude account 2.")
                and "sage" not in line
            )


async def test_a_connector_without_personas_is_as_before(tmp_path):
    async with env_with(tmp_path) as env:
        await env.agent("lonely-door", kind="chatgpt", tier="public")
        async with env.session("lonely-door") as s:
            me = await ok(s, "whoami")
            assert me["id"] == "lonely-door" and "you" not in me


async def test_a_new_connector_may_not_carry_a_name_that_is_taken(tmp_path):
    async with env_with(tmp_path, "shared-door") as env:
        db = env.app.state.db
        await alias.set_alias(db, None, "duet", "peer")
        for taken in ("sage-chats", "cloud-duet", "work-peer"):
            with pytest.raises(AgentError) as e:
                await env.agent(taken, kind="claude_app", tier="public")
            assert e.value.status == 409 and "chats-2" in e.value.message
        for name, kind in (("Sage", "claude_app"), ("my peer", "chatgpt"), ("Duet two", "gemini")):
            with pytest.raises(slots.SlotError, match="contains the name of"):
                await slots.create(db, "ayman", name, kind)
        for fine in ("Saget", "peers", "chats 2"):  # a name inside a longer word is another word
            await slots.create(db, "ayman", fine, "claude_app")
        await env.agent("local-sage")  # an agent that signs in by itself is no connector


async def test_a_renamed_door_keeps_its_token_mail_and_personas_and_the_old_id_reaches_it(tmp_path):
    async with env_with(tmp_path) as env:
        db = env.app.state.db
        async with env.session(OLD) as door, env.session("peer") as peer:
            await ok(peer, "send", to_agent=OLD, text="before")
            await ok(door, "send", to_agent="peer", text="from the door")
            done = await rename(db, "cli", OLD, NEW)
            assert done["dm_rooms"] == {f"dm:{OLD}:peer": f"dm:{NEW}:peer"}
            # the same session, so the same token
            assert (await ok(door, "whoami"))["connector_id"] == NEW
            assert (await ok(door, "whoami", persona="sage"))["parent_id"] == NEW
            await ok(peer, "send", to_agent=OLD, text="after, by the old id")
            got = (await ok(door, "read_inbox"))["messages"]
            assert [m["content"] for m in got] == ["before", "after, by the old id"]
        rooms = await db.fetchall("SELECT id FROM rooms WHERE kind='dm'")
        assert [r["id"] for r in rooms] == [f"dm:{NEW}:peer"]
        sent = await db.fetchone(
            "SELECT sender_id, room_id FROM messages WHERE body='from the door'"
        )
        assert sent is not None and tuple(sent) == (NEW, f"dm:{NEW}:peer")
        name = await db.fetchone("SELECT display_name FROM agents WHERE id='sage'")
        assert name is not None and name["display_name"] == f"sage · persona of {NEW}"
        assert await alias.resolve(db, OLD) == NEW
        assert not await db.fetchall("PRAGMA foreign_key_check")


async def test_a_rename_that_cannot_be_done_changes_nothing(tmp_path):
    async with env_with(tmp_path) as env:
        db = env.app.state.db
        for old, new in ((OLD, "peer"), (OLD, "ayman"), ("nobody-here", NEW), (OLD, "Not An Id")):
            with pytest.raises(alias.AliasError):
                await rename(db, "cli", old, new)
        assert await db.fetchone("SELECT 1 FROM agents WHERE id=?", (OLD,))


async def test_only_a_connector_can_be_given_another_id(tmp_path):
    async with env_with(tmp_path) as env:
        db = env.app.state.db
        await env.agent("lead")  # a real id on the live hub, and a word the hub stores
        for local in ("lead", "peer", "sage"):  # agents on a machine, and a persona
            with pytest.raises(alias.AliasError) as e:
                await rename(db, "cli", local, "boss")
            assert e.value.code == "not_a_connector"


async def test_a_door_whose_id_is_also_a_stored_word_keeps_the_word(tmp_path):
    async with env_with(tmp_path, "member") as env:
        db = env.app.state.db
        async with env.session("peer") as peer:
            await ok(peer, "send", to_agent="member", text="hi")
        roles = "SELECT COUNT(*) AS n FROM members WHERE role='member'"
        before = (await db.fetchone(roles))["n"]
        assert before
        await rename(db, "cli", "member", NEW)
        assert (await db.fetchone(roles))["n"] == before


async def test_a_team_with_the_doors_id_keeps_its_domains(tmp_path):
    async with env_with(tmp_path, "member") as env:
        db = env.app.state.db
        ts = "2026-12-29T00:00:00.000Z"
        async with db.write() as c:
            await c.execute(
                "INSERT INTO domains(id, name, position, created_at, updated_at) VALUES ('d','Business',0,?,?)",
                (ts, ts),
            )
            for n, kind in enumerate(("agent", "team")):
                await c.execute(
                    "INSERT INTO domain_owners(domain_id, position, owner_kind, owner_id) VALUES ('d',?,?,'member')",
                    (n, kind),
                )
        await rename(db, "cli", "member", NEW)
        rows = await db.fetchall("SELECT owner_kind, owner_id FROM domain_owners ORDER BY position")
        assert [tuple(r) for r in rows] == [("agent", NEW), ("team", "member")]


async def test_a_running_break_and_a_second_review_do_not_keep_the_old_id(tmp_path):
    async with env_with(tmp_path, "member") as env:
        db = env.app.state.db
        async with db.write() as c:
            for key, agents in (("one", "member,peer"), ("two", "member-2,peer")):
                await c.execute(
                    "INSERT INTO loop_breaks(key, room_id, agents, kind, step, base) VALUES (?,'r',?,'pair',1,'')",
                    (key, agents),
                )
            await c.execute(  # refused, though not one of the break's agents
                "INSERT INTO loop_breaks(key, room_id, agents, kind, step, base, refused) VALUES ('three','r','a,b,peer','hop',1,'','b,member')"
            )
            await c.execute(
                "INSERT INTO card_second_reviews(task_id, reviewer_id, requested_at, named_by) VALUES ('t','peer','2026-12-29','member')"
            )
        await rename(db, "cli", "member", NEW)
        left = [r["key"] for r in await db.fetchall("SELECT key FROM loop_breaks")]
        assert left == ["two"]  # another agent whose name only begins the same keeps its break
        named = await db.fetchone("SELECT named_by FROM card_second_reviews")
        assert named["named_by"] == NEW


@pytest.mark.guard
async def test_every_column_that_looks_like_it_names_an_agent_is_classified(tmp_path):
    looks = re.compile(
        r"agent|sender|owner|author|assignee|asker|uploader|door|parent|_by$|_to$|holder|reviewer|lead|actor|reporter|who"
    )
    not_ids = {  # reviewed: a name, a kind, a flag, a count or a message id
        ("cloud_slots", "owner_approves"),  # a flag
        ("agents", "agent_card"), ("agents", "agent_type"), ("messages", "caused_by"), ("goals", "authors"),
        ("facts", "valid_to"), ("fact_history", "valid_to"),
        ("loop_breaks", "agents"),  # "a,b": rename() ends the breaks that name the agent
        ("domains", "own_owners"), ("domain_owners", "owner_kind"), ("sort_examples", "owner_kind"),  # a flag, a kind; owner_id moves with the others
        ("project_info", "summary_by"), ("project_info", "found_by"),  # 'ayman' or 'sorter', never an agent that can be renamed
        ("blocker_passes", "read_by"),  # 'haiku' or 'words'
        ("blocker_passes", "who"),  # whom a past attempt went to, a record; the attempt is a task, whose assignee is renamed
        # "by" a date: deadlines
        ("facts", "check_by"), ("items", "accept_by"), ("items", "finish_by"), ("item_turns", "accept_by"), ("item_turns", "finish_by"),
    }  # fmt: skip
    async with env_with(tmp_path) as env:
        db = env.app.state.db
        unknown = []
        for t in await db.fetchall(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE '%fts%'"
        ):
            for c in await db.fetchall("SELECT name FROM pragma_table_info(?)", (t["name"],)):
                pair = (t["name"], c["name"])
                known = (
                    c["name"] in ID_NAMES
                    or pair in ID_COLUMNS
                    or pair in not_ids
                    or t["name"] == "audit_log"
                )
                if looks.search(c["name"]) and not known:
                    unknown.append(pair)
        assert not unknown, "say in hub/agents/rename.py (or here) whether these hold agent ids"


async def test_the_refusal_ends_when_every_suggestion_is_taken_too(tmp_path):
    async with env_with(tmp_path, "shared-door") as env:
        db = env.app.state.db
        await alias.set_alias(db, None, "chats", "peer")
        with pytest.raises(slots.SlotError, match="contains no agent's name"):
            async with asyncio.timeout(5):
                await slots.create(db, "ayman", "my chats", "claude_app")
