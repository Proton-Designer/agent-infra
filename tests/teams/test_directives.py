"""Directives (TASK-150, §3): CRUD, scope/permission matrix, filters, goals compatibility."""

from __future__ import annotations

from tests.teams.conftest import make_team

D = {
    "title": "Ship KG 2.0",
    "definition_of_done": "All pointers re-indexed",
    "due_at": "2020-01-02T00:00:00Z",
    "assign": {"team_id": "kg2"},
}


async def test_create_and_read_with_permission_matrix(hub):
    t = await make_team(hub)
    # needs hub:directives (or owner): lead/director yes; engineer, outsider, noscope no
    for who, code in (
        ("e1", 403),
        ("outsider", 403),
        ("noscope", 403),
        ("lead", 201),
        ("director", 201),
        ("owner", 201),
    ):
        r = await t.call(who, "POST", "/v1/directives", json={**D, "title": f"D {who}"})
        assert r.status_code == code, (who, r.text)
    r = await t.call("owner", "POST", "/v1/directives", json=D)
    d = r.json()
    assert (
        d["team_id"] == "kg2"
        and d["assignees"] == [{"kind": "team", "team_id": "kg2"}]
        and d["rank"] >= 1
    )
    assert (
        d["overdue_days"] > 0
        and d["progress"] == {"done": 0, "total": 0}
        and d["created_by"] == "ayman"
    )
    # visibility: members of the team see it, outsiders get 404 and an empty list
    assert (await t.call("e1", "GET", f"/v1/directives/{d['id']}")).status_code == 200
    assert (await t.call("outsider", "GET", f"/v1/directives/{d['id']}")).status_code == 404
    assert (await t.call("outsider", "GET", "/v1/directives?status=all")).json()["directives"] == []
    assert len((await t.call("e1", "GET", "/v1/directives?status=all")).json()["directives"]) >= 4


async def test_validation(hub):
    t = await make_team(hub)
    bad = [
        {**D, "title": ""}, {**D, "definition_of_done": ""}, {**D, "due_at": "tomorrow-ish"}, {**D, "assign": {}},
        {**D, "assign": {"team_id": "ghost"}}, {**D, "assign": {"agent_ids": ["ghost"]}},
        {**D, "assign": {"team_id": "kg2", "agent_ids": ["x"]}}, {**D, "details": "x" * 8001},
    ]  # fmt: skip
    for b in bad:
        r = await t.call("owner", "POST", "/v1/directives", json=b)
        assert r.status_code in (404, 422), (b, r.text)
    ok = await t.call(
        "owner",
        "POST",
        "/v1/directives",
        json={**D, "assign": {"agent_ids": ["kg2-engineer-1", "kg2-engineer-2"]}},
    )
    assert (
        ok.status_code == 201 and ok.json()["team_id"] is None and len(ok.json()["assignees"]) == 2
    )
    # an agent assignee sees it though not "team"-scoped
    assert (await t.call("e1", "GET", f"/v1/directives/{ok.json()['id']}")).status_code == 200


async def test_update_assign_archive_filters_and_counts(hub):
    t = await make_team(hub)
    a = (await t.call("owner", "POST", "/v1/directives", json=D)).json()
    b = (
        await t.call(
            "owner", "POST", "/v1/directives", json={**D, "title": "Second", "due_at": None}
        )
    ).json()
    assert b["rank"] == a["rank"] + 1 and b["overdue_days"] == 0
    # TASK-210 (lead decision): the lead reports, the creator or Ayman accepts; it cannot declare its own team's directive done
    refused = await t.call("lead", "PATCH", f"/v1/directives/{a['id']}", json={"status": "done"})
    assert refused.status_code == 403
    r = await t.call(
        "owner",
        "PATCH",
        f"/v1/directives/{a['id']}",
        json={"status": "done", "rank": 5, "due_at": "2030-05-06T07:08:09Z"},
    )
    assert r.status_code == 200 and r.json()["status"] == "done" and r.json()["overdue_days"] == 0
    row = await hub.db.fetchone("SELECT target_date, due_at FROM goals WHERE id=?", (a["id"],))
    assert row["target_date"] == "2030-05-06"  # kept in sync with due_at
    assert (
        await t.call("e1", "PATCH", f"/v1/directives/{a['id']}", json={"title": "x"})
    ).status_code == 403
    assert (
        await t.call("owner", "PATCH", f"/v1/directives/{a['id']}", json={"status": "bogus"})
    ).status_code == 422
    assert (
        await t.call("owner", "PATCH", f"/v1/directives/{a['id']}", json={"nope": 1})
    ).status_code == 422
    lst = (await t.call("owner", "GET", "/v1/directives?status=active")).json()
    assert [d["id"] for d in lst["directives"]] == [b["id"]] and lst["counts"] == {
        "active": 1,
        "completed": 1,
        "archived": 0,
        "all": 2,
    }
    assert (await t.call("owner", "GET", "/v1/directives?status=completed")).json()["directives"][
        0
    ]["id"] == a["id"]
    assert (await t.call("owner", "GET", "/v1/directives?status=nonsense")).status_code == 422
    # reassign to agents; admin may archive but not create; engineers cannot archive
    assert (
        await t.call(
            "owner",
            "PUT",
            f"/v1/directives/{b['id']}/assign",
            json={"agent_ids": ["kg2-engineer-1"]},
        )
    ).json()["assignees"] == [{"kind": "agent", "agent_id": "kg2-engineer-1"}]
    assert (await t.call("e1", "DELETE", f"/v1/directives/{b['id']}")).status_code == 403
    assert (await t.call("admin", "DELETE", f"/v1/directives/{b['id']}")).status_code == 204
    cnt = (await t.call("owner", "GET", "/v1/directives?status=all")).json()["counts"]
    assert cnt["archived"] == 1 and cnt["active"] == 0
    assert (await t.call("owner", "DELETE", "/v1/directives/ghost")).status_code == 404


async def test_old_goals_keep_working_and_are_not_directives(hub):
    t = await make_team(hub)
    r = await t.call(
        "owner", "POST", "/v1/goals", json={"title": "Old style goal", "target_date": "2026-12-01"}
    )
    assert r.status_code == 201 and r.json()["target_date"] == "2026-12-01"
    assert (await t.call("owner", "GET", "/v1/directives?status=all")).json()["directives"] == []
    d = (await t.call("owner", "POST", "/v1/directives", json=D)).json()
    g = (
        await t.call("owner", "GET", f"/v1/goals/{d['id']}")
    ).json()  # the same row through the goals API
    assert g["title"] == D["title"]
    hist = (await t.call("owner", "GET", f"/v1/directives/{d['id']}")).json()["history"]
    assert hist and hist[0]["action"] == "directive.create"
