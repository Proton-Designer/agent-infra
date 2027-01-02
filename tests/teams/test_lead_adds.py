"""Item 31: a team's own lead adds a member by a tool call; the team room says who did it."""

from __future__ import annotations

from hub.teams import service as teams
from tests.mcp.conftest import Env, with_env
from tests.teams.test_teams_mcp import call, setup


@with_env
async def test_a_lead_adds_to_its_own_team_and_nobody_else_does(env: Env):
    await setup(env)
    db = env.app.state.db
    got, err = await call(env, "kg2-lead-1", "team_add_member", team="kg2", role_title="Scribe")
    assert not err, got
    row = await db.fetchone("SELECT role_key, model, parent_agent_id FROM team_members WHERE team_id='kg2' AND agent_id=?", (got["agent_id"],))  # fmt: skip
    assert (row["role_key"], row["model"], row["parent_agent_id"]) == (
        "engineer",
        "sonnet",
        "kg2-lead-1",
    )
    [shown] = await teams.added_by_others(db, "2000")  # Activity: who added whom
    assert (shown["by_id"], shown["agent_id"], shown["role_title"]) == ("kg2-lead-1", got["agent_id"], "Scribe")  # fmt: skip
    said = await db.fetchone("SELECT body FROM messages WHERE kind='system' ORDER BY seq DESC LIMIT 1")  # fmt: skip
    assert said["body"].startswith("Scribe joined under ") and ", added by " in said["body"]
    for who in ("kg2-engineer-1", "stranger"):
        got, err = await call(env, who, "team_add_member", team="kg2", role_title="Extra")
        assert err, (who, got)
    got, err = await call(env, "kg2-lead-1", "team_add_member", team="kg2", role_title="Boss", role_key="lead")  # fmt: skip
    assert err, got  # never a second lead
    count = await db.fetchone("SELECT COUNT(*) AS n FROM team_members WHERE team_id='kg2' AND removed_at IS NULL")  # fmt: skip
    assert count["n"] == 4
