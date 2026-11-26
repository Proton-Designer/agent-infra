"""TASK-195b: /v1/goals follows the 60-character rule for a goals row that is a team directive (team_id set); plain goals keep their 200."""

from __future__ import annotations

from tests.teams.conftest import make_team

LONG = "x" * 61
OK = "y" * 60
MSG = "title max 60 chars; put the rest in details"


async def goals_token(hub):
    return await hub.make("goalsman", scopes=["hub:read", "hub:goals"])


async def test_a_team_directive_title_cannot_be_lengthened_through_the_goals_api(hub):
    t = await make_team(hub)
    r = await t.call(
        "owner",
        "POST",
        "/v1/directives",
        json={"title": OK, "definition_of_done": "d", "assign": {"team_id": "kg2"}},
    )
    assert r.status_code in (200, 201), r.text
    did = r.json().get("id") or r.json()["directive"]["id"]
    row = await hub.db.fetchone("SELECT team_id FROM goals WHERE id=?", (did,))
    assert row["team_id"] == "kg2"
    # the owner (hub:goals, owner tier) tries the goals API
    r = await t.call("owner", "PATCH", f"/v1/goals/{did}", json={"title": LONG})
    assert r.status_code == 422 and MSG in r.text
    assert (await hub.db.fetchone("SELECT title FROM goals WHERE id=?", (did,)))[
        "title"
    ] == OK  # unchanged
    r = await t.call("owner", "PATCH", f"/v1/goals/{did}", json={"title": "z" * 60})
    assert (
        r.status_code == 409 and "/v1/directives" in r.text
    )  # TASK-210A: only the directives API writes a directive
    assert (await hub.db.fetchone("SELECT title FROM goals WHERE id=?", (did,)))["title"] == OK


async def test_a_plain_goal_keeps_the_older_200_character_limit(hub):
    t = await make_team(hub)
    r = await t.call("owner", "POST", "/v1/goals", json={"title": "g" * 120})
    assert r.status_code in (200, 201), r.text  # a personal goal has no team: not affected
    gid = r.json().get("id") or r.json()["goal"]["id"]
    r = await t.call("owner", "PATCH", f"/v1/goals/{gid}", json={"title": "h" * 200})
    assert r.status_code == 200, r.text
    r = await t.call("owner", "PATCH", f"/v1/goals/{gid}", json={"title": "h" * 201})
    assert r.status_code == 422  # still capped at 200 by the goals API itself
