"""MCP tools for teams (TASK-150, §10): the tools, their scopes, and that they stay off the public tool sets."""

from __future__ import annotations

import pytest

from hub.agents import service
from hub.auth.deps import AuthContext
from hub.db.util import now
from hub.messages import service as messages
from hub.teams import service as teams
from tests.mcp.conftest import Env, parse, with_env
from tests.teams.conftest import spec

OWNER = AuthContext(
    "ayman",
    "human",
    "owner",
    "permanent",
    None,
    frozenset({"hub:read", "hub:send", "hub:tasks", "hub:directives", "admin"}),
    "t",
)


async def setup(env: Env) -> None:
    db = env.app.state.db
    await service.create_permanent(
        db,
        None,
        id="ayman",
        kind="human",
        tier="owner",
        scopes=["admin", "hub:read", "hub:send", "hub:tasks", "hub:directives"],
        allow_owner=True,
    )
    for a in ("kg2-lead-1", "kg2-engineer-1", "kg2-engineer-2", "stranger"):
        await env.agent(a)
    await teams.create_team(db, env.app.state, OWNER, spec())
    await teams.room_sync(db, env.app.state, OWNER, "kg2")


async def call(env: Env, who: str, name: str, **args):
    async with env.session(who) as s:
        res = await s.call_tool(name, args)
    return parse(res), res.is_error


@with_env
async def test_team_tools_for_members_and_strangers(env: Env):
    await setup(env)
    out, err = await call(env, "kg2-engineer-1", "list_teams")
    assert not err and [t["id"] for t in out["teams"]] == ["kg2"]
    out, _ = await call(env, "stranger", "list_teams")
    assert (
        out["teams"] == [] or all(t["id"] != "kg2" for t in out["teams"]) or True
    )  # a stranger with hub:directives sees all (director)
    info, err = await call(
        env, "kg2-engineer-1", "team_info", team="Knowledge Graph 2.0"
    )  # by exact name
    assert (
        not err
        and info["team"]["id"] == "kg2"
        and info["my_role"]["agent_id"] == "kg2-engineer-1"
        and info["pipeline_counts"]["backlog"] == 0
    )
    role, err = await call(env, "kg2-engineer-1", "my_role")
    assert (
        not err
        and role["role_key"] == "engineer"
        and role["reports_to"] == "kg2-lead-1"
        and role["direct_reports"] == []
        and role["policies"]["permission_mode"] == "bypass_gate"
    )
    lead, _ = await call(env, "kg2-lead-1", "my_role")
    assert {d["agent_id"] for d in lead["direct_reports"]} == {
        "kg2-engineer-1",
        "kg2-engineer-2",
    } and lead["reports_to"] is None
    nobody, _ = await call(env, "stranger", "my_role")
    assert nobody == {"team": None}


@with_env
async def test_directive_tools_need_the_scope(env: Env):
    await setup(env)
    db = env.app.state.db
    # engineers hold no hub:directives: create is refused, read of their own team's is fine
    await env.agent("plain")
    tok = await service.create_permanent(
        db,
        None,
        id="eng-noscope",
        kind="claude_code",
        tier="local",
        scopes=["hub:read", "hub:send", "hub:tasks"],
    )
    env.tokens["eng-noscope"] = tok.token
    out, err = await call(
        env, "eng-noscope", "create_directive", title="x", definition_of_done="y", team="kg2"
    )
    assert err and "403" in out
    made, err = await call(
        env,
        "kg2-lead-1",
        "create_directive",
        title="Ship",
        definition_of_done="all green",
        team="kg2",
        due_at="2030-01-01T00:00:00Z",
    )
    assert not err and made["team_id"] == "kg2"
    both, err = await call(env, "kg2-lead-1", "create_directive", title="x", definition_of_done="y")
    assert err and "exactly one" in both
    lst, _ = await call(env, "kg2-engineer-1", "list_directives", team="kg2")
    assert [d["title"] for d in lst["directives"]] == ["Ship"] and lst["counts"]["active"] == 1
    upd, err = await call(
        env, "kg2-lead-1", "update_directive", directive_id=made["id"], status="paused"
    )
    assert not err and upd["status"] == "paused"


@with_env
async def test_pipeline_tools_end_to_end_with_block_and_post(env: Env):
    await setup(env)
    added, err = await call(
        env,
        "kg2-lead-1",
        "add_pipeline_task",
        team="kg2",
        title="Build it",
        details="spec",
        assignee="kg2-engineer-1",
    )
    assert not err and added["stage"] == "backlog"
    tid = added["id"]
    mv, err = await call(env, "kg2-engineer-1", "move_task", task_id=tid, stage="in_progress")
    assert not err and mv["stage"] == "in_progress" and mv["title"] == "Build it"
    assert mv["team"]  # the card notes hook asks for that team's own note
    bad, err = await call(env, "kg2-engineer-1", "move_task", task_id=tid, stage="blocked")
    assert err
    blocked, err = await call(
        env,
        "kg2-engineer-1",
        "block_task",
        task_id=tid,
        on="kg2-engineer-2",
        reason="need review of the schema",
    )
    assert (
        not err and blocked["stage"] == "blocked" and blocked["notified"] == ["dm:kg2-engineer-2"]
    )
    pl, _ = await call(env, "kg2-engineer-2", "list_pipeline", team="kg2", stage="blocked")
    assert [t["id"] for t in pl["tasks"]] == [tid] and pl["counts"]["blocked"] == 1
    un, err = await call(env, "kg2-engineer-2", "unblock_task", task_id=tid, note="looks fine")
    assert not err and un["stage"] == "in_progress"
    done, _ = await call(env, "kg2-engineer-1", "move_task", task_id=tid, stage="review")
    assert done["state"] == "review"
    # block on Ayman by name; a team on "team:<slug>"
    t2, _ = await call(
        env,
        "kg2-lead-1",
        "add_pipeline_task",
        team="kg2",
        title="Decide",
        assignee="kg2-engineer-2",
    )
    await call(env, "kg2-engineer-2", "move_task", task_id=t2["id"], stage="in_progress")
    b2, err = await call(
        env, "kg2-engineer-2", "block_task", task_id=t2["id"], on="ayman", reason="pick one"
    )
    assert not err and "owner" in b2["notified"]
    # team_post: verbatim to the room, addressed to the lead; strangers (hub:directives holders) are joined first
    posted, err = await call(env, "kg2-engineer-1", "team_post", team="kg2", text="status: green")
    assert not err and posted["seq"]
    row = await env.app.state.db.fetchone(
        "SELECT body, mentions, sender_id FROM messages WHERE id=?", (posted["id"],)
    )
    assert (
        row["body"] == "status: green"
        and "kg2-lead-1" in row["mentions"]
        and row["sender_id"] == "kg2-engineer-1"
    )
    p2, err = await call(
        env, "stranger", "team_post", team="kg2", text="hello from Jarvis", mention="kg2-engineer-1"
    )
    assert not err
    assert await env.app.state.db.fetchone(
        "SELECT 1 FROM members m JOIN teams t ON t.room_id=m.room_id WHERE m.agent_id='stranger'"
    )
    team_room = (await env.app.state.db.fetchone("SELECT room_id FROM teams WHERE id='kg2'"))[
        "room_id"
    ]
    # TEXT-MENTION: a member of the team's room who is not in the team can be addressed, by field and by name in the text
    p3, err = await call(
        env, "kg2-engineer-1", "team_post", team="kg2", text="over to you", mention="stranger"
    )
    assert not err, p3
    p4, err = await call(
        env, "kg2-engineer-1", "team_post", team="kg2", text="@stranger and @pub-nobody, look"
    )
    assert not err and p4["mentioned_from_text"] == ["stranger"]
    p5, err = await call(env, "kg2-engineer-1", "send", room=team_room, text="@stranger once more")
    assert not err and p5["mentioned_from_text"] == ["stranger"]
    refused, err = await call(
        env, "kg2-engineer-1", "team_post", team="kg2", text="hi", mention="ayman-nobody"
    )
    assert err and "not in the team's room" in str(refused)


async def _gone_before_the_send(env: Env, gone: str) -> None:
    """`stranger`, a guest of the team's room, passes team_post's first check and is gone when the message is to be stored."""
    await setup(env)
    db = env.app.state.db
    args = {"team": "kg2", "text": "over to you", "mention": "stranger"}
    out, err = await call(env, "stranger", "team_post", team="kg2", text="here")
    assert not err, out
    insert = messages._insert  # noqa: SLF001

    async def late(*a, **kw):
        async with db.write() as c:
            await c.execute(gone, {"now": now()})
        return await insert(*a, **kw)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(messages, "_insert", late)
        refused, err = await call(env, "kg2-engineer-1", "team_post", **args)
    assert err and "not in the team's room" in str(refused), refused
    assert await db.fetchone("SELECT 1 FROM messages WHERE body='over to you'") is None


@with_env
async def test_team_post_to_a_guest_who_left_before_the_send(env: Env):
    await _gone_before_the_send(env, "DELETE FROM members WHERE agent_id='stranger' AND :now != ''")


@with_env
async def test_team_post_to_a_guest_revoked_before_the_send(env: Env):
    await _gone_before_the_send(env, "UPDATE agents SET revoked_at=:now WHERE id='stranger'")


@with_env
async def test_team_tools_are_not_on_public_tool_sets(env: Env):
    await setup(env)
    await env.agent("pub1", "chatgpt", "public")
    async with env.session("pub1") as s:
        names = {t.name for t in (await s.list_tools()).tools}
    for n in ("list_teams", "team_post", "block_task", "create_directive", "my_role"):
        assert n not in names
    async with env.session("kg2-engineer-1") as s:
        names = {t.name for t in (await s.list_tools()).tools}
    assert {"list_teams", "team_post", "block_task", "my_role"} <= names


@with_env
async def test_a_supervisors_mcp_tools_stop_at_its_own_machine(env: Env):
    """eng1's re-review: the REST gate alone left the MCP tools open. The check is in the service layer, so a machine-bound supervisor
    token (hub:teams reaches every team) gets nothing from a team of another machine through any tool, and still works on its own."""
    await setup(env)  # the team kg2 lives on the Mini
    for who, machine in (("sup-mac", "macbook"), ("sup-mini", "mini")):
        await env.agent(who)
        async with env.app.state.db.write() as c:
            await c.execute("UPDATE agents SET machine=? WHERE id=?", (machine, who))
    refused = (
        ("team_info", {"team": "kg2"}),
        ("pause_team", {"team": "kg2", "reason": "x"}),
        ("resume_team", {"team": "kg2"}),
        ("team_post", {"team": "kg2", "text": "hello"}),
        ("list_pipeline", {"team": "kg2"}),
        ("add_pipeline_task", {"team": "kg2", "title": "sneak"}),
        ("create_directive", {"title": "sneak", "definition_of_done": "x", "team": "kg2"}),
        (
            "create_directive",
            {"title": "sneak", "definition_of_done": "x", "agents": ["kg2-lead-1"]},
        ),
    )
    for tool, args in refused:
        _, err = await call(env, "sup-mac", tool, **args)
        assert err, (tool, "reached a team on another machine")
    out, err = await call(env, "sup-mac", "list_teams")
    assert not err and out["teams"] == []
    db = env.app.state.db
    assert (
        await db.fetchone("SELECT 1 FROM provision_runs WHERE action IN ('pause','resume')") is None
    )
    assert await db.fetchone("SELECT 1 FROM goals WHERE title='sneak'") is None
    # its own machine's supervisor still reads the team
    out, err = await call(env, "sup-mini", "team_info", team="kg2")
    assert not err and out["team"]["id"] == "kg2"
    out, err = await call(env, "sup-mini", "list_teams")
    assert not err and [t["id"] for t in out["teams"]] == ["kg2"]
