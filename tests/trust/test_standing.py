"""Who may be offered as a speaker (roadmap item 34): standing assistants only, so the list never needs pruning."""

from __future__ import annotations

import pytest

from hub.trust import service
from tests.hubtest import as_

OLD = "2026-01-01T00:00:00.000Z"
# what each one is, beside a plain permanent local agent
NOT_STANDING = {
    "session": "UPDATE agents SET lifecycle='session' WHERE id='x'",
    "subagent": "UPDATE agents SET lifecycle='ephemeral', kind='subagent' WHERE id='x'",
    "service": "UPDATE agents SET kind='sdk_worker' WHERE id='x'",
    "external": "UPDATE agents SET trust_tier='external' WHERE id='x'",
    "gone": f"UPDATE agents SET revoked_at='{OLD}' WHERE id='x'",
    "member": "INSERT INTO team_members(team_id, agent_id, role_key, role_title, model, added_at)"
    f" VALUES ('t1','x','lead','Team lead','opus','{OLD}')",
    "door": f"INSERT INTO personas(agent_id, door_id, created_by, created_at) VALUES ('p','x','ayman','{OLD}')",
    "shared connector": "INSERT INTO oauth_grants(client_id, slot, agent_id, client_name, created_at)"
    f" VALUES ('c','','x','Some app','{OLD}')",
}
STANDING = {
    "plain": "SELECT 1",
    "named chat": f"INSERT INTO personas(agent_id, door_id, created_by, created_at) VALUES ('x','p','ayman','{OLD}')",
    "own address": "INSERT INTO oauth_grants(client_id, slot, agent_id, client_name, created_at)"
    f" VALUES ('c','x','x','Some app','{OLD}')",
    "left its team": "INSERT INTO team_members(team_id, agent_id, role_key, role_title, model, added_at, removed_at)"
    f" VALUES ('t1','x','engineer','Engineer','sonnet','{OLD}','{OLD}')",
}


async def make(w, how: str) -> None:
    async with w.db.write() as c:
        await c.execute("DELETE FROM hub_state WHERE key=?", (service.SPEAKERS_KEY,))
        for i in ("x", "p"):
            await c.execute(
                "INSERT INTO agents(id, display_name, kind, lifecycle, trust_tier, scopes, created_at)"
                " VALUES (?,?,'claude_code','permanent','local','[]',?)",
                (i, i, OLD),
            )
        await c.execute(
            "INSERT INTO teams(id, name, host, created_at, updated_at) VALUES ('t1','T','mini',?,?)",
            (OLD, OLD),
        )
        await c.execute(how)


async def choose(w, *ids: str) -> int:
    r = await w.client.put("/v1/trust/speakers", json={"ids": list(ids)}, headers=as_("ayman"))
    return r.status_code


@pytest.mark.parametrize("what", NOT_STANDING)
async def test_these_are_never_offered_and_cannot_be_chosen(w, what):
    await make(w, NOT_STANDING[what])
    assert "x" not in await service.candidates(w.db)
    assert await choose(w, "x") == 422
    assert await service.speakers(w.db) == []


@pytest.mark.parametrize("what", STANDING)
async def test_a_standing_assistant_is_offered_and_can_be_chosen(w, what):
    await make(w, STANDING[what])
    assert "x" in await service.candidates(w.db)
    assert await choose(w, "x") == 200
    assert await service.speakers(w.db) == ["x"]


async def test_one_chosen_before_stays_visible_so_that_he_can_take_it_off(w):
    await make(w, "SELECT 1")
    assert await choose(w, "x", "p") == 200
    async with w.db.write() as c:
        await c.execute(NOT_STANDING["member"])
    assert "x" in await service.candidates(w.db)
    assert await choose(w, "x") == 200  # taking the other one off does not trip over this one
    assert await choose(w) == 200
    assert "x" not in await service.candidates(w.db)
    assert await choose(w, "x") == 422  # and back on is no longer possible


async def test_an_agent_that_is_gone_drops_off_by_itself(w):
    await make(w, "SELECT 1")
    assert await choose(w, "x", "p") == 200
    async with w.db.write() as c:
        await c.execute(NOT_STANDING["gone"])
    assert await service.speakers(w.db) == ["p"]
    assert await choose(w, "p") == 200
