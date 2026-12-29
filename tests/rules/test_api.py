"""/v1/rules over a real database and real tokens: what the seed puts in force, who may change it, schedules and hand
switches over time, the one change notice, and violations."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import httpx
from fastapi import FastAPI

from hub.auth.tokens import issue_token
from hub.db import migrate
from hub.db.conn import Database
from hub.db.util import now
from hub.delivery.notify import Notifier
from hub.rules import service, tick
from hub.rules.api import router
from hub.rules.catalog import CATALOG

AGENTS = [
    ("ayman", "human", "owner", ["admin"]),
    ("boss2", "claude_code", "owner", ["admin"]),
    ("agent-hub-eng1", "claude_code", "local", []),
    ("solo", "claude_code", "local", []),
    ("duet", "claude_app", "public", []),
]


@asynccontextmanager
async def rig(tmp_path):
    db = await Database.open(str(tmp_path / "hub.db"))
    await migrate.migrate(db)
    await migrate.seed(db)
    await service.sync_catalog(db)
    tokens = {}
    async with db.write() as c:
        for aid, kind, tier, scopes in AGENTS:
            await c.execute(
                "INSERT INTO agents(id, kind, lifecycle, trust_tier, scopes, machine, created_at)"
                " VALUES (?,?,'permanent',?,?,'mini',?)",
                (aid, kind, tier, json.dumps(scopes), now()),
            )
            tokens[aid] = (await issue_token(c, aid, None))[1]
        await c.execute(
            "INSERT INTO teams(id, name, host, policies, status, created_at, updated_at)"
            " VALUES ('agent-hub','Agent Hub','mini','{\"no_subagents\": false}','running',?,?)",
            (now(), now()),
        )
        await c.execute(
            "INSERT INTO team_members(team_id, agent_id, role_title, role_key, model, added_at)"
            " VALUES ('agent-hub','agent-hub-eng1','Engineer','engineer','sonnet',?)",
            (now(),),
        )
    app = FastAPI()
    app.state.db = db
    app.state.notifier = Notifier()
    app.include_router(router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://t"
    ) as http:

        async def call(who, method, path, **kw):
            headers = {"Authorization": f"Bearer {tokens[who]}", **kw.pop("headers", {})}
            return await http.request(method, f"/v1/rules{path}", headers=headers, **kw)

        yield db, call, http, tokens, app
    await db.close()


def values(out):
    return {r["key"]: r["value"] for r in out["rules"]}


async def notices(db, agent_id):
    rows = await db.fetchall(
        "SELECT m.body FROM messages m JOIN members x ON x.room_id=m.room_id AND x.agent_id=?"
        " WHERE m.sender_id='system' AND m.data LIKE '%rules_changed%'",
        (agent_id,),
    )
    return len(rows)


async def test_the_seed_keeps_todays_behaviour(tmp_path):
    async with rig(tmp_path) as (db, call, *_):
        eng = (await call("agent-hub-eng1", "GET", "/me")).json()
        assert values(eng) == {
            "pipeline_hygiene": True,
            "commit_identity": True,
            "no_subagents": True,
            "compact_at_pct": 55,
        }
        assert eng["active_modes"] == [] and "subagents" in eng["text"]
        solo = (await call("solo", "GET", "/me")).json()
        assert "no_subagents" not in values(solo)  # only the agent-hub team
        duet = (await call("duet", "GET", "/me")).json()
        assert "compact_at_pct" not in values(duet)
        sched = (await call("ayman", "GET", "/schedules")).json()["schedules"]
        assert len(sched) == 2 and not any(s["enabled"] for s in sched)
        assert {r["key"] for r in await db.fetchall("SELECT key FROM rule_catalog")} == set(CATALOG)


async def test_me_has_an_etag(tmp_path):
    async with rig(tmp_path) as (_, call, *_):
        first = await call("solo", "GET", "/me")
        assert first.headers["etag"] == f'"{first.json()["hash"]}"'
        again = await call("solo", "GET", "/me", headers={"If-None-Match": first.headers["etag"]})
        assert again.status_code == 304 and again.content == b""


async def test_only_ayman_reads_or_changes_the_rules(tmp_path):
    async with rig(tmp_path) as (_, call, http, tokens, _app):
        body = {"scope_kind": "all", "rule_key": "no_push_main", "value": True}
        for who in (
            "solo",
            "agent-hub-eng1",
            "boss2",
            "duet",
        ):  # boss2: an owner-tier admin that is not him
            for method, path, kw in [
                ("GET", "/rulesets", {}),
                ("POST", "/rulesets/default/rules", {"json": body}),
                ("DELETE", "/rules/seed-subagents", {}),
                ("POST", "/activate", {"json": {"ruleset": "at-work", "target": "all"}}),
                ("GET", "/preview?agent=solo", {}),
                ("GET", "/violations", {}),
            ]:
                assert (await call(who, method, path, **kw)).status_code == 403, (who, path)
        assert (await http.get("/v1/rules/me")).status_code == 401
        # the console cookie: reads pass, a write without the same-origin htmx header does not
        cookie = {"Cookie": f"hub_session={tokens['ayman']}"}
        assert (await http.get("/v1/rules/rulesets", headers=cookie)).status_code == 200
        bare = await http.post("/v1/rules/rulesets", headers=cookie, json={"name": "x"})
        assert bare.status_code == 403
        htmx = await http.post(
            "/v1/rules/rulesets", headers={**cookie, "HX-Request": "true"}, json={"name": "x"}
        )
        assert htmx.status_code == 201


async def test_edits_are_validated_and_audited(tmp_path):
    async with rig(tmp_path) as (_, call, *_):

        async def add(**body):
            base = {"scope_kind": "all", "rule_key": "no_push_main", "value": True}
            return (
                await call("ayman", "POST", "/rulesets/default/rules", json={**base, **body})
            ).status_code

        assert await add(value="yes") == 422
        assert await add(rule_key="compact_at_pct", value=True) == 422
        assert await add(rule_key="compact_at_pct", value=5) == 422
        assert await add(rule_key="owner_notify", value="loud") == 422
        assert await add(rule_key="nope") == 422
        assert await add(rule_key="custom:Bad Key", value="x") == 422
        assert await add(scope_kind="team", scope_id="ghost") == 422
        assert await add(scope_kind="agent", scope_id="ghost") == 422
        for bad in (
            "agent-hub",
            "agent-hub:",
            "agent-hub:boss",
            "ghost:lead",
            ":lead",
            "agent-hub:lead:x",
        ):
            assert await add(scope_kind="team_role", scope_id=bad) == 422, bad
        assert await add(scope_kind="platform", scope_id="cray") == 422
        assert await add(conditions={"path": "x"}) == 422
        assert await add(locked="yes") == 422
        assert await add() == 201
        assert await add() == 409
        assert await add(rule_key="custom:tone", value="Answer in English.") == 201
        made = (await call("ayman", "GET", "/audit")).json()["audit"]
        assert [m["action"] for m in made] == ["create", "create"] and made[0]["actor"] == "ayman"
        assert (await call("ayman", "DELETE", "/rulesets/default")).status_code == 422


async def test_one_notice_per_change_and_only_to_whom_it_changes(tmp_path):
    async with rig(tmp_path) as (db, call, _http, _t, app):
        for who in ("solo", "agent-hub-eng1"):
            await call(who, "GET", "/me")
        r = await call(
            "ayman",
            "POST",
            "/rulesets/default/rules",
            json={
                "scope_kind": "agent",
                "scope_id": "solo",
                "rule_key": "report_max_lines",
                "value": 3,
            },
        )
        await tick.once(app.state)
        await tick.once(app.state)
        assert await notices(db, "solo") == 1 and await notices(db, "agent-hub-eng1") == 0
        preview = (await call("ayman", "GET", "/preview?agent=solo")).json()
        assert preview["hash"] != preview["loaded_hash"]  # drift until it reads again
        await call("solo", "GET", "/me")
        preview = (await call("ayman", "GET", "/preview?agent=solo")).json()
        assert preview["hash"] == preview["loaded_hash"]
        await call("ayman", "DELETE", f"/rules/{r.json()['id']}")
        assert await notices(db, "solo") == 2
        assert await notices(db, "duet") == 0  # never read any rules: nothing old to correct


async def test_a_schedule_opens_and_closes_on_time_and_a_hand_switch_wins_until_the_next_boundary(
    tmp_path,
):
    async with rig(tmp_path) as (db, call, *_):
        await call("agent-hub-eng1", "GET", "/me")
        made = await call(
            "ayman",
            "POST",
            "/schedules",
            json={
                "ruleset": "at-work",
                "target": "team:agent-hub",
                "days": list(("mon", "tue", "wed", "thu", "fri", "sat", "sun")),
                "start": "09:00",
                "end": "17:00",
                "tz": "UTC",
            },
        )
        assert made.status_code == 201, made.text
        day = (datetime.now(UTC) + timedelta(days=2)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )

        async def at(hour, minute=0):
            moment = day.replace(hour=hour, minute=minute)
            await service.reconcile(db, moment)
            out = await service.resolve_agent(db, "agent-hub-eng1", at=moment)
            return [
                (m["ruleset"], m["source"], m["until"][11:16] if m["until"] else None)
                for m in out["active_modes"]
            ]

        assert await at(8, 59) == []
        assert await at(9) == [("at-work", "schedule", "17:00")]
        # by hand at 10:00: it wins until the schedule's next boundary
        await service.activate(
            db, "ayman", "overnight-build", "team:agent-hub", at=day.replace(hour=10)
        )
        assert await at(10, 1) == [("overnight-build", "manual", "17:00")]
        assert await at(17) == []
        # back to Default inside a window holds for the rest of that window, not the next one
        day += timedelta(days=1)
        assert await at(9) == [("at-work", "schedule", "17:00")]
        await service.deactivate(db, "ayman", "team:agent-hub", at=day.replace(hour=11))
        assert await at(11, 1) == [] and await at(16, 59) == []
        day += timedelta(days=1)
        assert await at(9) == [("at-work", "schedule", "17:00")]
        # an explicit end sooner than the boundary
        until = day.replace(hour=12).isoformat()
        await service.activate(
            db, "ayman", "overnight-build", "team:agent-hub", until, at=day.replace(hour=11)
        )
        assert await at(11, 59) == [("overnight-build", "manual", "12:00")]
        assert await at(12) == [
            ("at-work", "schedule", "17:00")
        ]  # the window is still open: the schedule resumes


async def test_overlapping_schedules_of_one_target_are_refused(tmp_path):
    async with rig(tmp_path) as (_, call, *_):
        base = {
            "ruleset": "at-work",
            "target": "all",
            "days": ["mon"],
            "start": "09:00",
            "end": "17:00",
        }
        assert (await call("ayman", "POST", "/schedules", json=base)).status_code == 201
        clash = {**base, "ruleset": "overnight-build", "start": "16:00", "end": "18:00"}
        assert (await call("ayman", "POST", "/schedules", json=clash)).status_code == 409
        off = await call("ayman", "POST", "/schedules", json={**clash, "enabled": False})
        assert off.status_code == 201
        on = await call("ayman", "PATCH", f"/schedules/{off.json()['id']}", json={"enabled": True})
        assert on.status_code == 409
        other = await call(
            "ayman", "POST", "/schedules", json={**clash, "target": "team:agent-hub"}
        )
        assert other.status_code == 201
        for bad in (
            {"ruleset": "default"},
            {"days": ["funday"]},
            {"start": "9"},
            {"target": "team:no"},
            {"tz": "x/y"},
        ):
            assert (
                await call("ayman", "POST", "/schedules", json={**base, **bad})
            ).status_code == 422, bad


async def test_a_switch_by_hand_changes_what_an_agent_is_under(tmp_path):
    async with rig(tmp_path) as (db, call, *_):
        before = (await call("solo", "GET", "/me")).json()
        done = await call(
            "ayman", "POST", "/activate", json={"ruleset": "Overnight build", "target": "all"}
        )
        assert done.status_code == 200 and done.json()["activations"][0]["until"] is None
        after = (await call("solo", "GET", "/me")).json()
        assert values(after)["compact_at_pct"] == 50 and values(after)["no_subagents"] is True
        assert (
            after["hash"] != before["hash"]
            and after["active_modes"][0]["name"] == "Overnight build"
        )
        await call("ayman", "POST", "/deactivate", json={"target": "all"})
        assert (await call("solo", "GET", "/me")).json()["hash"] == before["hash"]
        past = {"ruleset": "at-work", "target": "all", "until": "2020-01-01T00:00:00Z"}
        assert (await call("ayman", "POST", "/activate", json=past)).status_code == 422


async def test_the_teams_switch_and_the_default_ruleset_say_the_same(tmp_path):
    async with rig(tmp_path) as (db, call, *_):

        async def policy():
            row = await db.fetchone("SELECT policies FROM teams WHERE id='agent-hub'")
            assert row is not None
            return json.loads(row["policies"])["no_subagents"]

        await call("ayman", "DELETE", "/rules/seed-subagents")
        assert await policy() is False
        assert "no_subagents" not in values((await call("agent-hub-eng1", "GET", "/me")).json())
        await service.sync_team_policy(db, "ayman", "agent-hub", True)
        assert await policy() is True
        assert values((await call("agent-hub-eng1", "GET", "/me")).json())["no_subagents"] is True
        await service.sync_team_policy(db, "ayman", "agent-hub", False)
        assert await policy() is False
        both = [service.sync_team_policy(db, "ayman", "agent-hub", True) for _ in range(2)]
        await asyncio.gather(*both)  # two switch-ons at the same moment: neither is an error
        assert await policy() is True
        await service.sync_team_policy(db, "ayman", "agent-hub", False)
        # a team whose own setting is on is under the rule even with no row
        async with db.write() as c:
            await c.execute(
                "UPDATE teams SET policies='{\"no_subagents\": true}' WHERE id='agent-hub'"
            )
        mine = (await call("agent-hub-eng1", "GET", "/me")).json()
        assert next(r for r in mine["rules"] if r["key"] == "no_subagents")["locked"] is True


async def test_violations_are_the_tokens_own_and_rate_limited(tmp_path):
    async with rig(tmp_path) as (db, call, *_):
        body = {
            "rule_key": "no_subagents",
            "detail": "Agent denied\n\n" + "x" * 900,
            "agent_id": "ayman",
            "source": "git",
        }
        assert (await call("solo", "POST", "/violations", json=body)).status_code == 201
        assert (
            await call("solo", "POST", "/violations", json={"rule_key": "zzz", "detail": "d"})
        ).status_code == 422
        rows = (await call("ayman", "GET", "/violations?agent=solo")).json()["violations"]
        assert (
            rows[0]["agent_id"] == "solo"
            and rows[0]["source"] == "hook"
            and len(rows[0]["detail"]) == 500
        )
        codes = [
            (await call("solo", "POST", "/violations", json=body)).status_code for _ in range(30)
        ]
        assert codes[-1] == 429


async def test_affects_counts_the_agents_a_layer_reaches(tmp_path):
    async with rig(tmp_path) as (_, call, *_):

        async def affects(**body):
            return (await call("ayman", "POST", "/affects", json=body)).json()["agents"]

        assert await affects(scope_kind="team", scope_id="agent-hub") == ["agent-hub-eng1"]
        assert await affects(scope_kind="role", scope_id="engineer") == ["agent-hub-eng1"]
        assert await affects(scope_kind="team_role", scope_id="agent-hub:engineer") == [
            "agent-hub-eng1"
        ]
        assert await affects(scope_kind="team_role", scope_id="agent-hub:lead") == []
        assert await affects(scope_kind="platform", scope_id="claude_ai") == ["duet"]
        assert len(await affects(scope_kind="all")) == 4


async def test_a_member_not_created_yet_already_resolves(tmp_path):
    async with rig(tmp_path) as (db, *_):
        async with db.write() as c:
            await c.execute(
                "INSERT INTO team_members(team_id, agent_id, role_title, role_key, model, added_at)"
                " VALUES ('agent-hub','agent-hub-eng9','Engineer','engineer','sonnet',?)",
                (now(),),
            )
        out = await service.resolve_agent(db, "agent-hub-eng9")
        assert values(out)["no_subagents"] is True and out["platform"] == "claude_code"


async def test_no_false_drift_for_an_agent_that_reads_with_its_repo(tmp_path):
    async with rig(tmp_path) as (_, call, *_):
        body = {
            "scope_kind": "all",
            "rule_key": "no_push_main",
            "value": True,
            "conditions": {"repo": "web"},
        }
        assert (
            await call("ayman", "POST", "/rulesets/default/rules", json=body)
        ).status_code == 201
        await call("solo", "GET", "/me?repo=web")
        seen = (await call("ayman", "GET", "/preview?agent=solo")).json()
        assert seen["hash"] == seen["loaded_hash"] and "no_push_main" in values(seen)
