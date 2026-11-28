# ruff: noqa: F811
"""TEAM-MEMBERS-UI, the console: the node menu's forms add below / beside / above, edit and remove, as the signed-in owner."""

from __future__ import annotations

import json
from html import unescape
from typing import Any

import pytest

from tests.console.test_console import HX, login
from tests.teams.conftest import hub, make_team  # noqa: F401

pytestmark = pytest.mark.asyncio
BASE = "/dashboard/agents/teams/kg2/member"
LEAD, E1, E2 = "kg2-lead-1", "kg2-engineer-1", "kg2-engineer-2"


async def parents(hub: Any) -> dict[str, str | None]:
    rows = await hub.db.fetchall(
        "SELECT agent_id, parent_agent_id FROM team_members WHERE team_id='kg2' AND removed_at IS NULL"
    )
    return {r["agent_id"]: r["parent_agent_id"] for r in rows}


def add(node: str, mode: str, **kw: str) -> dict[str, str]:
    return {"node": node, "mode": mode, "name": "Newcomer", "role": "reviewer", "model": "haiku", "effort": "low",
            "parent": node, **kw}  # fmt: skip


async def team(hub: Any) -> Any:
    await make_team(hub)
    return await login(hub)


async def test_the_chart_carries_the_menu_and_the_forms_open(hub):
    c = await team(hub)
    h = (await c.get("/dashboard/fragments/teams/kg2/hierarchy")).text
    assert f'data-members="{BASE}"' in h
    tree = json.loads(unescape(h.split('data-tree="')[1].split('"')[0]))
    assert [m["lead"] for m in tree] == [True, False, False]
    for mode, words in (
        ("below", "under"),
        ("beside", "beside"),
        ("above", "above"),
        ("edit", "Edit"),
    ):
        r = await c.get(f"{BASE}?node={E1}&mode={mode}")
        assert r.status_code == 200 and words in r.text and "data-member" in r.text, mode
    r = await c.get(f"{BASE}/remove?node={E1}")
    assert (
        "open tasks go back to the pipeline unassigned" in r.text
        and "identity is revoked" in r.text
    )
    assert "cannot be removed" in (await c.get(f"{BASE}/remove?node={LEAD}")).text
    assert (await c.get(f"{BASE}?node=nobody&mode=edit")).status_code == 404
    js = (await c.get("/dashboard/static/teams.js")).text
    assert "data-node-menu" in js and "form[data-member]" in js


async def test_add_below_beside_and_above_place_the_new_agent(hub):
    c = await team(hub)
    for node, mode, name in (
        (E1, "below", "Under"),
        (E1, "beside", "Beside"),
        (E1, "above", "Above"),
    ):
        parent = E1 if mode == "below" else LEAD
        r = await c.post(f"{BASE}/save", headers=HX, data=add(node, mode, name=name, parent=parent))
        assert r.status_code == 200, (mode, r.text)
    got = await parents(hub)
    new = {
        r["role_title"]: r["agent_id"]
        for r in await hub.db.fetchall("SELECT agent_id, role_title FROM team_members")
    }
    assert got[new["Under"]] == E1 and got[new["Beside"]] == LEAD
    assert got[new["Above"]] == LEAD and got[E1] == new["Above"]  # inserted between
    runs = await hub.db.fetchall("SELECT 1 FROM provision_runs WHERE action='edit'")
    assert len(runs) >= 3  # the host is told
    audits = await hub.db.fetchall("SELECT 1 FROM audit_log WHERE action='team.member.add'")
    assert len(audits) == 3
    for mode in ("beside", "above"):
        r = await c.post(f"{BASE}/save", headers=HX, data=add(LEAD, mode))
        assert r.status_code == 422 and "lead" in r.text


async def test_edit_changes_only_what_differs_and_remove_needs_the_confirm(hub):
    c = await team(hub)
    form = {"node": E1, "mode": "edit", "name": "Builder", "role": "researcher", "model": "opus", "effort": "max",
            "parent": E2}  # fmt: skip
    assert (await c.post(f"{BASE}/save", headers=HX, data=form)).status_code == 200
    m = await hub.db.fetchone("SELECT * FROM team_members WHERE agent_id=?", (E1,))
    assert (m["role_title"], m["role_key"], m["model"], m["effort"], m["parent_agent_id"]) == (
        "Builder", "researcher", "opus", "max", E2,
    )  # fmt: skip
    r = await c.post(f"{BASE}/save", headers=HX, data=form)
    assert r.status_code == 422 and "Nothing changed" in r.text
    r = await c.post(f"{BASE}/save", headers=HX, data={**form, "node": E2, "parent": E1})
    assert r.status_code == 422 and "cycle" in r.text  # E1 is under E2 now
    r = await c.post(f"{BASE}/remove", headers=HX, data={"node": E2})
    assert r.status_code == 422 and E2 in await parents(hub)
    assert (
        await c.post(f"{BASE}/remove", data={"node": E2, "confirm": "yes"})
    ).status_code == 403  # csrf
    r = await c.post(f"{BASE}/remove", headers=HX, data={"node": E2, "confirm": "yes"})
    assert r.status_code == 200, r.text
    assert await parents(hub) == {LEAD: None, E1: LEAD}
    r = await c.post(f"{BASE}/remove", headers=HX, data={"node": LEAD, "confirm": "yes"})
    assert r.status_code == 422 and "lead" in r.text
