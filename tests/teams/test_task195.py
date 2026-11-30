# pyright: reportOptionalSubscript=false
"""TASK-195: task and directive titles are at most 60 characters on REST and MCP ("put the rest in details")."""

from __future__ import annotations

from hub.agents.service import create_permanent
from tests.mcp.conftest import Env, with_env
from tests.teams.conftest import make_team
from tests.teams.test_teams_mcp import call, setup

LONG = "x" * 61
OK = "y" * 60
MSG = "title max 60 chars; put the rest in details"


async def boss(env: Env) -> None:
    made = await create_permanent(
        env.app.state.db,
        None,
        id="boss",
        kind="human",
        tier="owner",
        scopes=["admin", "hub:read", "hub:send", "hub:tasks", "hub:directives"],
        allow_owner=True,
    )
    env.tokens["boss"] = made.token


async def test_rest_rejects_a_long_task_title_and_accepts_exactly_60(hub):
    t = await make_team(hub)
    r = await t.call("lead", "POST", "/v1/teams/kg2/tasks", json={"title": LONG})
    assert r.status_code == 422 and MSG in r.text
    r = await t.call("lead", "POST", "/v1/teams/kg2/tasks", json={"title": "  " + OK + "  "})
    assert r.status_code == 201, r.text
    r = await t.call("lead", "POST", "/v1/teams/kg2/tasks", json={"title": "   "})
    assert r.status_code == 422


async def test_rest_rejects_a_long_directive_title_on_create_and_update(hub):
    t = await make_team(hub)
    body = {"definition_of_done": "done", "assign": {"team_id": "kg2"}}
    r = await t.call("owner", "POST", "/v1/directives", json={"title": LONG, **body})
    assert r.status_code == 422 and MSG in r.text
    r = await t.call("owner", "POST", "/v1/directives", json={"title": OK, **body})
    assert r.status_code in (200, 201), r.text
    did = r.json().get("id") or r.json()["directive"]["id"]
    r = await t.call("owner", "PATCH", f"/v1/directives/{did}", json={"title": LONG})
    assert r.status_code == 422 and MSG in r.text
    r = await t.call("owner", "PATCH", f"/v1/directives/{did}", json={"title": "short"})
    assert r.status_code == 200, r.text


@with_env
async def test_mcp_tools_return_the_tool_error_for_a_long_title(env: Env):
    await setup(env)
    await boss(env)
    out, err = await call(env, "kg2-lead-1", "add_pipeline_task", team="kg2", title=LONG)
    assert err and MSG in str(out)
    out, err = await call(env, "kg2-lead-1", "add_pipeline_task", team="kg2", title=OK)
    assert not err
    out, err = await call(
        env, "boss", "create_directive", team="kg2", title=OK, definition_of_done="d"
    )
    assert not err
    out, err = await call(
        env, "boss", "create_directive", team="kg2", title=LONG, definition_of_done="d"
    )
    assert err and MSG in str(out)
    out, err = await call(
        env, "kg2-lead-1", "post_task", title=LONG, spec="s", to_agent="kg2-engineer-1"
    )
    assert err and MSG in str(out)


@with_env
async def test_the_tool_descriptions_and_the_rule_say_short_title(env: Env):
    from hub_teams.charter import PIPELINE_RULE

    await setup(env)
    await boss(env)
    assert "max 60 chars" in PIPELINE_RULE
    async with env.session("boss") as s:
        tools = {x.name: x.description for x in (await s.list_tools()).tools}
    for name in ("add_pipeline_task", "create_directive", "post_task"):
        assert "60 chars" in (tools[name] or ""), name
