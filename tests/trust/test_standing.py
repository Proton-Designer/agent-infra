"""Who is offered as a speaker (roadmap item 34): standing assistants only, so the list never needs pruning. Who is chosen stays chosen,
and what a speaker's word can do is not touched."""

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
async def test_these_are_never_offered(w, what):
    await make(w, NOT_STANDING[what])
    assert "x" not in await service.candidates(w.db)


@pytest.mark.parametrize("what", STANDING)
async def test_a_standing_assistant_is_offered(w, what):
    await make(w, STANDING[what])
    assert "x" in await service.candidates(w.db)


async def test_whoever_is_chosen_stays_chosen_and_visible_and_can_be_taken_off(w):
    await make(w, "SELECT 1")
    assert await choose(w, "x", "p") == 200
    async with w.db.write() as c:
        await c.execute(NOT_STANDING["member"])
    assert "x" in await service.candidates(w.db)
    assert await service.speakers(w.db) == ["p", "x"]
    assert await choose(w, "p") == 200
    assert "x" not in await service.candidates(w.db)


async def test_a_speakers_word_counts_as_before_also_when_it_is_no_longer_offered(w):
    """bob is a session: never offered now, chosen before. His own words still count, a mail he passes on still does not."""
    assert await w.speaks("bob", await w.say("bob", "Ayman said the harbour job is on for Friday"))
    mail = await w.mail("bob")
    await w.sweep()
    assert not await w.speaks("bob", mail)


async def test_a_chosen_agent_that_is_gone_is_not_shown(w):
    await make(w, "SELECT 1")
    assert await choose(w, "x", "p") == 200
    async with w.db.write() as c:
        await c.execute(NOT_STANDING["gone"])
    assert await service.candidates(w.db) == ["p"]
