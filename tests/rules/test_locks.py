"""R1 review: a locked rule cannot be shed by changing a team (only Ayman may), and an unlocked row is not a floor."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from hub.agents import service as agents
from hub.auth.deps import AuthContext
from hub.db.util import now
from hub.delivery.notify import Notifier
from hub.rooms.errors import HubError
from hub.rules import guard, service, tick
from hub.teams import provision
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
        app_state = type("S", (), {"notifier": Notifier()})()
        await refused(
            teams.update_member(db, app_state, LEAD, "agent-hub", ENG, role_key="reviewer")
        )
        await teams.update_member(
            db, app_state, LEAD, "agent-hub", ENG, role_key="engineer"
        )  # same role
        async with db.write() as c:
            await c.execute(
                "DELETE FROM rules WHERE ruleset_id='at-work' AND rule_key='no_push_main'"
            )
        await guard.check_leaving(
            db, LEAD, "agent-hub"
        )  # only the locked commit identity (everyone) is left


async def test_leaving_the_team_that_locks_subagents_is_refused(tmp_path):
    async with rig(tmp_path) as (db, *_):
        await refused(guard.check_leaving(db, LEAD, "agent-hub"))
        await guard.check_leaving(db, AYMAN, "agent-hub")
        row = await db.fetchone("SELECT removed_at FROM team_members WHERE agent_id=?", (ENG,))
        assert row is not None and row["removed_at"] is None  # asking changed nothing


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


@pytest.mark.guard
def test_no_rule_that_is_only_text_looks_enforced():
    from hub.console.rules import ENFORCEMENT
    from hub.rules.catalog import CATALOG

    assert {ENFORCEMENT[e][0] for e in ("tools", "hub")} == {"Enforced by hub"}
    assert ENFORCEMENT["net"][0] == "Safety net" and ENFORCEMENT["reminder"][0] == "Reminder only"
    for entry in CATALOG.values():
        assert set(entry.enforced) <= set(ENFORCEMENT), entry.key
    for key in ("commit_identity", "owner_notify", "report_max_lines", "no_questions_to_owner"):
        assert CATALOG[key].enforcement()["claude_code"] == "reminder", key
    for key in ("compact_at_pct", "pipeline_hygiene", "max_tasks_in_flight"):
        assert CATALOG[key].enforcement()["claude_code"] == "net", key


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
        assert CATALOG["compact_at_pct"].enforcement()["claude_code"] == "net"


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


DIRECTOR = AuthContext(
    "boss2", "claude_code", "owner", "permanent", None, frozenset({"admin"}), "t"
)


async def claimed_run(db, action, requested_by):
    async with db.write() as c:
        run = await provision.create_run(c, "agent-hub", action, requested_by)
        await c.execute(
            "INSERT INTO provision_runs(id, team_id, run_id, action, step, state, detail, at) VALUES (?,?,?,?,?,?,?,?)",
            (
                run["id"] + "-r",
                "agent-hub",
                run["id"],
                action,
                "_run",
                "running",
                '{"claimed_by": "boss2"}',
                now(),
            ),
        )
    return run["id"]


async def status_of(db):
    row = await db.fetchone("SELECT status FROM teams WHERE id='agent-hub'")
    assert row is not None
    return row["status"]


async def test_neither_a_status_edit_nor_a_finished_run_archives_past_a_lock(tmp_path):
    async with rig(tmp_path) as (db, _call, _http, _t, app):
        await team_with_lead(db)
        await refused(teams.update_team(db, app.state, DIRECTOR, "agent-hub", status="archived"))
        run = await claimed_run(db, "start", "boss2")
        await refused(provision.finish_run(db, app.state, DIRECTOR, run, "succeeded", "archived"))
        theirs = await claimed_run(db, "archive", "boss2")
        await refused(provision.finish_run(db, app.state, DIRECTOR, theirs, "succeeded"))
        assert await status_of(db) == "running"
        assert (await service.resolve_agent(db, ENG))["teams"] == ["agent-hub"]
        # the archive Ayman asked for goes through, whoever's host finishes it
        his = await claimed_run(db, "archive", "ayman")
        await provision.finish_run(db, app.state, DIRECTOR, his, "succeeded")
        assert await status_of(db) == "archived"


# where a raw write of a team's status or members may live: guarded, or unable to archive or end a membership
UNGUARDED = {
    ("teams/provision.py", "archive_now"): "its callers must be guarded (checked below)",
    ("teams/provision.py", "sweep_silent"): "sets status 'failed' only",
    ("teams/service.py", "lead_lifecycle"): "paused or running only",
    ("teams/service.py", "lifecycle"): "sets status 'stopped' only",
    ("teams/service.py", "create_team"): "a new team: nobody leaves anything",
}
RAW = re.compile(
    r"UPDATE\s+teams\s+SET\s+(status|\{)|UPDATE\s+team_members\s+SET|DELETE\s+FROM\s+(teams|team_members)\b"
    r"|INTO\s+team_members\b|UPDATE\s+agents\s+SET\s+[^\"']*\b(wake|kind|machine)\s*=",
    re.I,
)


@pytest.mark.guard
def test_no_write_to_teams_members_or_platforms_escapes_the_guard():
    hub = Path(__file__).resolve().parents[2] / "hub"
    escaped = []
    for path in sorted(hub.rglob("*.py")):
        source = path.read_text()
        name = path.relative_to(hub).as_posix()
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            body = ast.get_source_segment(source, node) or ""
            writes = RAW.search(body) or (node.name != "archive_now" and "archive_now(" in body)
            guarded = "guarded_write(" in body or "guarded_agent_write(" in body
            if writes and not guarded and (name, node.name) not in UNGUARDED:
                escaped.append(f"{name}:{node.name}")
    assert escaped == [], "route these through hub.rules.guard.guarded_write: " + ", ".join(escaped)
    assert RAW.search("UPDATE teams SET status='archived'") and RAW.search(
        'f"UPDATE teams SET {cols}"'
    )


async def test_a_wake_change_that_moves_an_agent_off_a_locked_platform_is_refused(tmp_path):
    async with rig(tmp_path) as (db, call, *_):
        async with db.write() as c:
            await c.execute("UPDATE agents SET wake='{\"type\": \"codex\"}' WHERE id='solo'")
        body = {
            "scope_kind": "platform",
            "scope_id": "codex",
            "rule_key": "no_push_main",
            "value": True,
            "locked": True,
        }
        assert (
            await call("ayman", "POST", "/rulesets/default/rules", json=body)
        ).status_code == 201
        # the agent dropping its own wake, and an admin who is not Ayman doing it for it
        await refused(agents.set_wake(db, "solo", None, tier="local"))
        await refused(agents.set_wake_for(db, "boss2", "solo", None))
        assert (await service.resolve_agent(db, "solo"))["platform"] == "codex"
        assert [v["agent_id"] for v in await service.violations(db)] == ["boss2", "solo"]
        await agents.set_wake_for(db, "ayman", "solo", None)
        assert (await service.resolve_agent(db, "solo"))["platform"] == "claude_code"
        await agents.set_wake(db, "solo", None, tier="local")  # nothing to lose: allowed


async def test_moving_onto_a_locked_platform_is_not_refused(tmp_path):
    async with rig(tmp_path) as (db, *_):
        async with guard.guarded_agent_write(db, "solo", "solo", "a wake change") as c:
            await c.execute("UPDATE agents SET wake='{\"type\": \"codex\"}' WHERE id='solo'")
        assert (await service.resolve_agent(db, "solo"))["platform"] == "codex"


async def test_a_locked_rule_for_one_teams_role_is_guarded(tmp_path):
    async with rig(tmp_path) as (db, call, _http, _t, app):
        await team_with_lead(db)
        await lock_role(call, scope_kind="team_role", scope_id="agent-hub:engineer")
        mine = {r["key"]: r for r in (await service.resolve_agent(db, ENG))["rules"]}
        assert mine["no_push_main"]["source"]["scope_id"] == "agent-hub:engineer"
        assert "no_push_main" not in values(await service.resolve_agent(db, "lead"))
        await refused(teams.update_member(db, app.state, LEAD, "agent-hub", ENG, role_key="custom"))
        await refused(teams.remove_member(db, app.state, LEAD, "agent-hub", ENG))
        await teams.update_member(db, app.state, AYMAN, "agent-hub", ENG, role_key="custom")
        assert "no_push_main" not in values(await service.resolve_agent(db, ENG))
