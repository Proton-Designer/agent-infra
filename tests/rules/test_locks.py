"""R1 review: a locked rule cannot be shed by changing a team (only Ayman may), and an unlocked row is not a floor."""

from __future__ import annotations

import pytest

from hub.auth.deps import AuthContext
from hub.db.util import now
from hub.delivery.notify import Notifier
from hub.rooms.errors import HubError
from hub.rules import guard, service, tick
from hub.teams import service as teams
from tests.rules.test_api import notices, rig, values

LEAD = AuthContext("lead", "claude_code", "local", "permanent", None, frozenset({"hub:tasks"}), "t")
AYMAN = AuthContext("ayman", "human", "owner", "permanent", None, frozenset({"admin"}), "t")
ENG = "agent-hub-eng1"


async def team_with_lead(db):
    async with db.write() as c:
        await c.execute(
            "INSERT INTO agents(id, kind, lifecycle, trust_tier, scopes, created_at)"
            " VALUES ('lead','claude_code','permanent','local','[]',?)",
            (now(),),
        )
        await c.execute(
            "INSERT INTO team_members(team_id, agent_id, role_title, role_key, model, added_at)"
            " VALUES ('agent-hub','lead','Lead','lead','opus',?)",
            (now(),),
        )
        await c.execute("UPDATE teams SET lead_agent_id='lead' WHERE id='agent-hub'")


async def lock_role(call, **extra):
    body = {
        "scope_kind": "role",
        "scope_id": "engineer",
        "rule_key": "no_push_main",
        "value": True,
        "locked": True,
    }
    r = await call(
        "ayman",
        "POST",
        f"/rulesets/{extra.pop('ruleset', 'default')}/rules",
        json={**body, **extra},
    )
    assert r.status_code == 201, r.text


async def refused(awaitable):
    with pytest.raises(HubError) as e:
        await awaitable
    assert e.value.status_code == 403 and "locked rule" in str(e.value.detail)


async def test_a_lead_cannot_shed_a_locked_rule_by_changing_a_role_or_removing_a_member(tmp_path):
    async with rig(tmp_path) as (db, call, _http, _t, app):
        await team_with_lead(db)
        await lock_role(call)
        await refused(teams.update_member(db, app.state, LEAD, "agent-hub", ENG, role_key="custom"))
        await refused(teams.remove_member(db, app.state, LEAD, "agent-hub", ENG))
        row = await db.fetchone(
            "SELECT role_key, removed_at FROM team_members WHERE agent_id=?", (ENG,)
        )
        assert row is not None and (row["role_key"], row["removed_at"]) == (
            "engineer",
            None,
        )  # nothing changed
        seen = await service.violations(db, "lead")
        assert len(seen) == 2 and seen[0]["source"] == "hub" and ENG in seen[0]["detail"]
        # Ayman may
        await teams.update_member(db, app.state, AYMAN, "agent-hub", ENG, role_key="custom")
        assert "no_push_main" not in values(await service.resolve_agent(db, ENG))


async def test_a_locked_rule_of_a_mode_that_is_off_counts_too_and_harmless_changes_pass(tmp_path):
    async with rig(tmp_path) as (db, call, *_):
        await team_with_lead(db)
        await lock_role(call, ruleset="at-work")
        await call("ayman", "DELETE", "/rules/seed-subagents")
        await refused(guard.check_role_changes(db, LEAD, "agent-hub", {ENG: "reviewer"}))
        await guard.check_role_changes(db, LEAD, "agent-hub", {ENG: "engineer"})  # same role
        async with db.write() as c:
            await c.execute(
                "DELETE FROM rules WHERE ruleset_id='at-work' AND rule_key='no_push_main'"
            )
        await guard.check_leaving(
            db, LEAD, "agent-hub", [ENG]
        )  # only the locked commit identity (everyone) is left


async def test_leaving_the_team_that_locks_subagents_is_refused(tmp_path):
    async with rig(tmp_path) as (db, *_):
        await refused(guard.check_leaving(db, LEAD, "agent-hub", [ENG]))
        await guard.check_leaving(db, AYMAN, "agent-hub", [ENG])
        await guard.check_leaving(db, LEAD, "agent-hub", ["not-created-yet"])


async def test_an_unlocked_team_row_is_not_turned_into_a_floor_by_the_team_setting(tmp_path):
    async with rig(tmp_path) as (db, call, *_):
        await call("ayman", "DELETE", "/rules/seed-subagents")
        for body in (
            {
                "scope_kind": "team",
                "scope_id": "agent-hub",
                "rule_key": "no_subagents",
                "value": True,
                "locked": False,
            },
            {"scope_kind": "agent", "scope_id": ENG, "rule_key": "no_subagents", "value": False},
        ):
            assert (
                await call("ayman", "POST", "/rulesets/default/rules", json=body)
            ).status_code == 201
        mine = next(
            r for r in (await service.resolve_agent(db, ENG))["rules"] if r["key"] == "no_subagents"
        )
        assert (mine["value"], mine["locked"]) == (False, False)


async def test_the_hash_covers_how_a_rule_is_enforced(tmp_path, monkeypatch):
    import dataclasses

    from hub.rules.catalog import CATALOG

    async with rig(tmp_path) as (db, *_):
        before = await service.resolve_agent(db, ENG)
        entry = CATALOG["no_subagents"]
        monkeypatch.setitem(
            CATALOG, "no_subagents", dataclasses.replace(entry, enforced=("reminder",) * 5)
        )
        assert (await service.resolve_agent(db, ENG))["hash"] != before["hash"]
        assert CATALOG["compact_at_pct"].enforcement()["claude_code"] == "reminder"


async def test_one_agent_that_cannot_be_resolved_does_not_silence_the_others(tmp_path, monkeypatch):
    async with rig(tmp_path) as (db, call, _http, _t, app):
        for who in ("agent-hub-eng1", "solo"):
            await call(who, "GET", "/me")
        real = service.resolve_agent

        async def broken(db, agent_id, *a, **kw):
            if agent_id == "agent-hub-eng1":
                raise RuntimeError("boom")
            return await real(db, agent_id, *a, **kw)

        monkeypatch.setattr(service, "resolve_agent", broken)
        async with db.write() as c:
            await c.execute("UPDATE rules SET value='60' WHERE id='seed-compact'")
            await c.execute("UPDATE rules SET value='false' WHERE id='seed-hygiene'")
        await tick.once(app.state)
        assert await notices(db, "solo") == 1


async def test_old_violations_and_audit_rows_are_dropped(tmp_path):
    async with rig(tmp_path) as (db, *_):
        async with db.write() as c:
            for i, at in enumerate(("2020-01-01T00:00:00.000Z", now())):
                await c.execute(
                    "INSERT INTO rule_violations VALUES (?,?,?,?,?,?)",
                    (f"v{i}", "solo", "no_push_main", "d", "hub", at),
                )
                await c.execute(
                    "INSERT INTO rule_audit VALUES (?,?,?,?,?,?,?,?)",
                    (f"a{i}", at, "ayman", "x", "rule", "r", None, None),
                )
        from hub.delivery.reaper import reap_once  # (importing it first at module level is a cycle)

        await reap_once(db, Notifier())
        assert [r["id"] for r in await db.fetchall("SELECT id FROM rule_violations")] == ["v1"]
        assert [r["id"] for r in await db.fetchall("SELECT id FROM rule_audit")] == ["a1"]


async def test_changing_the_lead_or_archiving_the_team_is_guarded_too(tmp_path):
    director = AuthContext(
        "boss2", "claude_code", "owner", "permanent", None, frozenset({"admin"}), "t"
    )
    async with rig(tmp_path) as (db, call, _http, _t, app):
        await team_with_lead(db)
        await lock_role(call, scope_id="lead", rule_key="no_destructive_git")
        await refused(teams.update_team(db, app.state, director, "agent-hub", lead_agent_id=ENG))
        await refused(teams.delete_team(db, app.state, director, "agent-hub"))
        team = await db.fetchone("SELECT lead_agent_id, status FROM teams WHERE id='agent-hub'")
        assert team is not None and (team["lead_agent_id"], team["status"]) == ("lead", "running")
        await teams.delete_team(db, app.state, AYMAN, "agent-hub")
