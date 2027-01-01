"""WIDGET-ACCESS: the reads of what is Ayman's, for a connector he grants `hub:owner_view`. Without it nothing shows the tools
exist; with it they only read. Every text here is made up: the repo is public."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from hub.agents import owner_view_lost, personas
from hub.agents import service as agents
from hub.auth import scopes as sc
from hub.console import answerable, needs_card
from hub.db.util import new_id, now
from hub.delivery import plan
from hub.mcp import tool_lists
from hub.oauth.service import OAuthError, checked_grant
from tests.mcp.conftest import Env, open_env, parse

DOOR, OTHER, LOCAL = "oauth-claude-ai-aaaa", "oauth-claude-ai-bbbb", "worker"
NEW = {"owner_needs", "plan_usage"}


async def set_up(env: Env) -> None:
    await env.agent(LOCAL)
    for who in (DOOR, OTHER):  # a public connector as it is made: never with the scope
        await env.agent(who, kind="claude_app", tier="public")
    await agents.change_scopes(env.app.state.db, "ayman", DOOR, [sc.OWNER_VIEW], grant=True)


async def listed(s) -> dict:
    return {t.name: t for t in (await s.list_tools()).tools}


async def call(s, tool: str, **args):
    r = await s.call_tool(tool, args)
    return r.is_error, parse(r)


def test_the_scope_is_in_no_default_and_is_never_handed_down():
    for tier in ("local", "external"):
        assert sc.OWNER_VIEW not in sc.TIER_MAX_SCOPES[tier]
    assert sc.OWNER_VIEW in sc.TIER_MAX_SCOPES["public"]  # he can grant it there
    assert sc.OWNER_VIEW in sc.NEVER_DELEGATED
    with pytest.raises(OAuthError):  # no approval page can hand it out
        checked_grant(["hub:read", sc.OWNER_VIEW])


async def test_without_the_scope_the_tools_are_not_there_and_a_call_is_refused(tmp_path):
    async with open_env(tmp_path) as env:
        await set_up(env)
        async with env.session(OTHER) as s:
            assert not NEW & set(await listed(s))
            for tool in NEW:
                bad, said = await call(s, tool)
                assert bad and "403: missing scope hub:owner_view" in str(said), tool
            bad, me = await call(s, "whoami")
            assert not bad and "owner_needs" not in str(me)
        given = await env.app.state.mcp.offer("claude_app", "public")
        assert not NEW & set(given.names)  # so no "new tools" note ever names them
        had = await tool_lists.noted(env.app.state.db, OTHER)
        assert had is not None and not NEW & had.names


async def test_the_holder_sees_them_as_reads_and_so_are_the_two_old_ones_it_polls(tmp_path):
    async with open_env(tmp_path) as env:
        await set_up(env)
        async with env.session(DOOR) as s:
            tools = await listed(s)
            assert NEW <= set(tools)
            for name in (*NEW, "list_agents", "get_history"):
                assert tools[name].annotations.read_only_hint is True, name
            assert "account" not in tools["plan_usage"].input_schema["properties"]


async def test_a_persona_of_the_holder_does_not_get_it(tmp_path, monkeypatch):
    monkeypatch.setenv("HUB_CHAT_KEYS", "1")
    try:
        async with open_env(tmp_path) as env:
            await set_up(env)
            await personas.create(env.app.state.db, "ayman", "chat-one", DOOR, "one chat")
            async with env.session(DOOR) as s:
                bad, said = await call(s, "owner_needs", persona="chat-one")
                assert bad and "hub:owner_view" in str(said)
    finally:
        personas.configure(False)


async def test_a_local_agent_has_its_plan_usage_as_before_and_no_owner_needs(tmp_path):
    async with open_env(tmp_path) as env:
        await set_up(env)
        async with env.session(LOCAL) as s:
            tools = await listed(s)
            assert "plan_usage" in tools and "owner_needs" not in tools
            bad, out = await call(s, "plan_usage")
            assert not bad and out == {
                "enabled": False
            }  # as before: the hub of a test does not measure
            bad, said = await call(s, "owner_needs")
            assert bad and "403" in str(said)


async def test_owner_needs_ranks_what_stops_work_first_and_counts_as_home_does(tmp_path):
    async with open_env(tmp_path) as env:
        await set_up(env)
        db = env.app.state.db
        old = (datetime.now(UTC) - timedelta(days=2)).isoformat().replace("+00:00", "Z")
        async with env.session(LOCAL) as s:
            for title in ("Pick the shelf colour", "Send the signed form"):
                bad, out = await call(s, "send", to_agent="ayman", text=f"{title}?")
                assert not bad, out
        async with db.write() as c:
            await c.execute(
                "INSERT INTO owner_asks(id, asker_id, question, options, default_option, deadline, created_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (new_id(), LOCAL, "Which day for the picnic?", '["Friday","Sunday"]', "Friday",
                 "2099-01-01T00:00:00.000Z", old),
            )  # fmt: skip
        async with env.session(DOOR) as s:
            bad, out = await call(s, "owner_needs")
            assert not bad, out
        card = await needs_card.build(db, env.app.state, "ayman", datetime.now(UTC))
        assert out["count"] == len((await answerable.split(db, "ayman", card["rows"])).answer) == 2
        ask = next(i for i in out["items"] if i["suggested_answer"])
        assert (
            ask["question"] == "Which day for the picnic?" and ask["suggested_answer"] == "Friday"
        )
        assert ask["urgency"] == "today" and ask["deadline"][:4] in ("2098", "2099")
        for item in out["items"]:
            assert len(item["title"]) <= 31 and item["urgency"] in ("now", "today", "can_wait")
            stamp = datetime.fromisoformat(item["waiting_since"])
            assert stamp.utcoffset() is not None
        assert now() and "instruction" not in str(out).lower()


async def test_the_plans_say_two_and_what_the_second_needs_and_no_account_name(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HUB_QUOTA_AWARE", "1")
    async with open_env(tmp_path) as env:
        await set_up(env)
        db = env.app.state.db

        async def reading(agent: str, account: str, five: float, hours_ago: float) -> None:
            at = datetime.now(UTC) - timedelta(hours=hours_ago)
            resets = (datetime.now(UTC) + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
            async with db.write() as c:
                await c.execute(
                    "INSERT INTO agent_usage(agent_id, five_hour_pct, five_hour_resets_at, seven_day_pct,"
                    " seven_day_resets_at, captured_at, account) VALUES (?,?,?,?,?,?,?)",
                    (
                        agent,
                        five,
                        resets,
                        12.0,
                        resets,
                        at.isoformat().replace("+00:00", "Z"),
                        account,
                    ),
                )

        await reading(LOCAL, "main", 40.0, 0)
        async with env.session(DOOR) as s:
            bad, out = await call(s, "plan_usage")
            assert not bad, out
            first, second = out["plans"]
            assert (
                first["label"] == "Main plan"
                and first["five_hour_used_pct"] == 40.0
                and first["current"]
            )
            assert second == {"label": "Second plan", "measured": False, "needs": second["needs"]}
            await reading(DOOR, "private-name-b", 7.0, 2)
            second = (await call(s, "plan_usage"))[1]["plans"][1]
            assert (
                second["measured"] and second["five_hour_used_pct"] == 7.0 and not second["current"]
            )
        assert "private-name-b" not in str(second) and LOCAL not in str(out)


@pytest.mark.parametrize("account", ["main", "other"])
async def test_a_local_agent_gets_exactly_what_it_got_before(tmp_path, monkeypatch, account):
    monkeypatch.setenv("HUB_QUOTA_AWARE", "1")
    async with open_env(tmp_path) as env:
        await set_up(env)
        async with env.session(LOCAL) as s:
            schema = (await listed(s))["plan_usage"].input_schema["properties"]
            assert "account" in schema
            got = (await call(s, "plan_usage", account=account))[1]
        want = {"enabled": True, **await plan.usage(env.app.state.db, account)}
        assert got == want


async def test_a_grant_dropped_by_a_new_approval_is_told_and_the_refusal_says_why(tmp_path):
    async with open_env(tmp_path) as env:
        await set_up(env)
        db = env.app.state.db
        async with db.write() as c:
            await owner_view_lost.noted(c, DOOR)
        await agents.change_scopes(db, "ayman", DOOR, [sc.OWNER_VIEW], grant=False)
        async with env.session(DOOR) as s:
            bad, said = await call(s, "owner_needs")
            assert bad and "lost their access after the Claude app was connected again" in str(said)
        told = await db.fetchall(
            "SELECT body FROM messages WHERE json_extract(data,'$.alert')='owner_view_lost'"
        )
        assert len(told) == 1 and f"grant-scope {DOOR} hub:owner_view" in told[0]["body"]
        await agents.change_scopes(db, "ayman", DOOR, [sc.OWNER_VIEW], grant=True)
        assert await owner_view_lost.refusal(db, DOOR) == owner_view_lost.REFUSED
