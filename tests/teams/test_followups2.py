# ruff: noqa: F811
"""FOLLOWUPS-2, the hub's side: a role change moves the member identity's scopes; a tap on a permission prompt nobody waits for
any more allows nothing and says so."""

from __future__ import annotations

import json
from typing import Any

import pytest

from hub.auth import scopes as sc
from hub.auth.deps import AuthContext
from hub.rooms.errors import HubError
from hub.teams import ask_owner
from tests.teams.conftest import hub, make_team  # noqa: F401
from tests.teams.test_identities import OK, setup  # noqa: F401

pytestmark = pytest.mark.asyncio

WORKER = {"hub:read", "hub:send", "hub:tasks"}
MANAGER = WORKER | {"hub:rooms", "hub:directives"}


async def scopes(hub: Any, aid: str) -> set[str]:
    row = await hub.db.fetchone("SELECT scopes FROM agents WHERE id=?", (aid,))
    return set(json.loads(row["scopes"]))


async def role(t: Any, aid: str, key: str) -> None:
    r = await t.call("owner", "PATCH", f"/v1/teams/kg2/members/{aid}", json={"role_key": key})
    assert r.status_code == 200, r.text


async def test_a_role_change_recomputes_a_provisioned_members_scopes(setup):
    t = setup
    r = await t.call("prov", "POST", "/v1/agents", json={"id": "kg2-engineer-9", **OK})
    assert r.status_code == 201, r.text
    await role(t, "kg2-engineer-9", "manager")
    assert await scopes(t.hub, "kg2-engineer-9") == MANAGER
    await role(t, "kg2-engineer-9", "reviewer")
    assert await scopes(t.hub, "kg2-engineer-9") == WORKER
    r = await t.call("owner", "PATCH", "/v1/teams/kg2", json={"lead_agent_id": "kg2-engineer-9"})
    assert r.status_code == 200, r.text
    assert await scopes(t.hub, "kg2-engineer-9") == MANAGER
    # an identity the provisioner did not make (an adopted member's own) keeps what it has
    before = await scopes(t.hub, "kg2-engineer-1")
    await role(t, "kg2-engineer-1", "manager")
    assert await scopes(t.hub, "kg2-engineer-1") == before


async def test_a_tap_after_the_permission_hook_stopped_waiting_allows_nothing(hub, monkeypatch):
    monkeypatch.setattr(ask_owner, "ON", True)
    await hub.make("worker-1")
    asker = AuthContext("worker-1", "claude_code", "local", "permanent", None, sc.ALL_SCOPES, "t")
    owner = AuthContext("ayman", "human", "owner", "permanent", None, sc.ALL_SCOPES, "t")
    state = hub.app.state
    options = ["Allow once", "Deny", "Ask at the terminal"]
    ids = []
    for n in range(2):
        got = await ask_owner.create(
            hub.db, state, asker, f"run {n}?", options, "Ask at the terminal", 5, reply="hook"
        )
        ids.append(got["ask_id"])
    ask_owner.hook_seen(state, ids[0])  # this hook is still reading
    await ask_owner.answer(hub.db, state, owner, ids[0], 0)
    with pytest.raises(HubError):
        await ask_owner.answer(hub.db, state, owner, ids[1], 0)  # this one went away
    got = {
        r["id"]: r["answered_by"]
        for r in await hub.db.fetchall("SELECT id, answered_by FROM owner_asks")
    }
    assert got == {ids[0]: "ayman", ids[1]: "default"}
    late = await ask_owner.late_taps(hub.db)
    assert [x["id"] for x in late] == [ids[1]]
    assert late[0]["text"].startswith("Expired: nothing was allowed.")
