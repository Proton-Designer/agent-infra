# ruff: noqa: F811
"""TRACK-3: a member moves to another team, and a retired member or team is brought back, through the console's own forms. The
identity stays: same id, same messages. The host's calls are made as the provisioner makes them."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from hub.agents import service as agents
from hub.teams import cloud_members
from hub.teams import service as teams
from tests.console.test_console import HX, login
from tests.teams.conftest import hub, spec  # noqa: F401

PROV = ["hub:read", "hub:send", "hub:teams", "hub:directives", "hub:provision"]
LEAD_ONLY = [{"key": "lead", "role_title": "Team lead", "role_key": "lead", "model": "opus"}]
AT = "/dashboard/agents/teams"


class World:
    def __init__(self, hub: Any, prov: str, web: Any) -> None:
        self.hub, self.prov, self.web = hub, prov, web
        self.tokens: dict[str, str] = {}

    async def api(self, method: str, path: str, token: str = "", **kw: Any) -> Any:
        return await self.hub.client.request(
            method, path, headers=self.hub.h(token or self.hub.admin), **kw
        )

    async def team(self, slug: str, **kw: Any) -> None:
        r = await self.api("POST", "/v1/teams", json=spec(id=slug, name=slug.title(), **kw))
        assert r.status_code == 201, r.text
        await self.host()

    async def host(self) -> None:
        """The supervisor: every waiting run is claimed and finished, and every member has an identity and a token."""
        db = self.hub.db
        rows = await db.fetchall(
            "SELECT run_id FROM provision_runs p WHERE step='_run' AND state='requested' AND NOT EXISTS (SELECT 1 FROM"
            " provision_runs q WHERE q.run_id=p.run_id AND q.step='_run' AND q.state!='requested') ORDER BY p.rowid"
        )
        for x in rows:
            run = f"/v1/provision-runs/{x['run_id']}"
            assert (await self.api("POST", f"{run}/claim")).status_code == 200
            r = await self.api("POST", f"{run}/finish", json={"state": "succeeded"})
            assert r.status_code == 200, r.text
        for m in await db.fetchall(
            "SELECT m.agent_id, t.name, m.role_title FROM team_members m JOIN teams t ON t.id=m.team_id"
            " WHERE m.removed_at IS NULL AND t.status!='archived'"
        ):
            aid = m["agent_id"]
            if aid in self.tokens:
                continue
            body = {"id": aid, "kind": "claude_code", "tier": "local", "machine": "mini",
                    "scopes": ["hub:read", "hub:send", "hub:tasks"], "display_name": f"{m['role_title']} ({m['name']})"}  # fmt: skip
            r = await self.api("POST", "/v1/agents", self.prov, json=body)
            if r.status_code == 409:
                r = await self.api("POST", f"/v1/agents/{aid}/token/rotate", self.prov)
            assert r.status_code < 300, f"{aid}: {r.status_code} {r.text}"
            self.tokens[aid] = r.json()["token"]

    async def retire(self, agent_id: str) -> int:
        """What the host does with a member that left a team: it revokes the identity, unless the hub says no."""
        r = await self.api("DELETE", f"/v1/agents/{agent_id}", self.prov)
        if r.status_code == 200:
            self.tokens.pop(agent_id, None)
        return r.status_code

    async def form(self, path: str, **data: str) -> Any:
        return await self.web.post(AT + path, data=data, headers=HX)

    async def row(self, sql: str, *args: Any) -> Any:
        return await self.hub.db.fetchone(sql, args)

    async def teams_of(self, agent_id: str) -> list[str]:
        rows = await self.hub.db.fetchall(
            "SELECT team_id FROM team_members WHERE agent_id=? AND removed_at IS NULL", (agent_id,)
        )
        return [r["team_id"] for r in rows]

    async def works(self, token: str) -> int:
        return (await self.api("GET", "/v1/agents/me", token)).status_code


async def world(hub: Any) -> World:
    prov = await hub.make("team-provisioner", scopes=PROV)
    async with hub.db.write() as c:
        await c.execute("UPDATE agents SET machine='mini' WHERE id='team-provisioner'")
    return World(hub, prov, await login(hub))


async def test_a_member_moves_with_its_name_and_its_messages(hub):  # noqa: F811
    w = await world(hub)
    await w.team("alpha")
    await w.team("beta", members=LEAD_ONLY)
    who = "alpha-engineer-1"
    token = w.tokens[who]
    r = await w.api("POST", f"/v1/dm/{who}/messages", w.tokens["alpha-lead-1"], json={"body": "before"})  # fmt: skip
    assert r.status_code == 201, r.text
    sheet = (await w.web.get(f"{AT}/alpha/members/{who}", headers=HX)).text
    assert 'data-qa="member-move-form"' in sheet and 'value="beta"' in sheet

    r = await w.form("/alpha/member/move", node=who, to="beta")
    assert r.status_code == 200, r.text
    assert await w.teams_of(who) == ["beta"]
    got = await w.row("SELECT parent_agent_id FROM team_members WHERE team_id='beta' AND agent_id=?", who)  # fmt: skip
    assert got["parent_agent_id"] == "beta-lead-1"
    shown = await w.row("SELECT display_name FROM agents WHERE id=?", who)
    assert shown["display_name"] == "Engineer (Beta)"
    # the host takes it out of the old team: the identity is a member elsewhere and is not revoked
    assert await w.retire(who) == 409
    await w.host()
    r = await w.api("GET", "/v1/inbox?limit=20", token)
    assert r.status_code == 200 and "before" in r.text
    # a host that has no token for it any more takes it over instead of being refused for the old name
    w.tokens.pop(who)
    await w.host()
    assert await w.works(w.tokens[who]) == 200


async def test_the_only_member_takes_its_team_with_it(hub):  # noqa: F811
    w = await world(hub)
    await w.team("solo", members=LEAD_ONLY)
    await w.team("beta", members=LEAD_ONLY)
    r = await w.form("/solo/member/move", node="solo-lead-1", to="beta")
    assert r.status_code == 200, r.text
    assert await w.teams_of("solo-lead-1") == ["beta"]
    assert (await w.row("SELECT status FROM teams WHERE id='solo'"))["status"] == "archived"
    moved = await w.row("SELECT role_key FROM team_members WHERE team_id='beta' AND agent_id='solo-lead-1'")  # fmt: skip
    assert moved["role_key"] == "engineer"  # a team has one lead
    assert await w.retire("solo-lead-1") == 409


async def test_who_cannot_be_moved(hub):  # noqa: F811
    w = await world(hub)
    await w.team("alpha")
    await w.team("beta", members=LEAD_ONLY)
    for node, to, why in (
        ("alpha-lead-1", "beta", "another lead"),
        ("alpha-engineer-1", "alpha", "already"),
        ("beta-lead-1", "beta", "not found"),
    ):
        r = await w.form("/alpha/member/move", node=node, to=to)
        assert r.status_code >= 400 and why in r.text, (node, to, r.text)
    # a lead's own token is not the owner's
    r = await w.hub.client.post(
        f"{AT}/alpha/member/move",
        data={"node": "alpha-engineer-1", "to": "beta"},
        headers={**HX, **hub.h(w.tokens["alpha-lead-1"])},
    )
    assert r.status_code in (303, 401, 403), r.status_code
    assert await w.teams_of("alpha-engineer-1") == ["alpha"]


async def test_two_presses_at_once_count_once(hub):  # noqa: F811
    w = await world(hub)
    await w.team("alpha")
    await w.team("beta", members=LEAD_ONLY)
    press = lambda: w.form("/alpha/member/move", node="alpha-engineer-1", to="beta")  # noqa: E731
    got = sorted(r.status_code for r in await asyncio.gather(press(), press()))
    assert got[0] == 200 and got[1] >= 400, got
    assert await w.teams_of("alpha-engineer-1") == ["beta"]
    assert (await w.form("/alpha/remove", kind="archive", confirm="yes")).status_code == 200
    await w.host()
    back = lambda: w.form("/alpha/back")  # noqa: E731
    got = sorted(r.status_code for r in await asyncio.gather(back(), back()))
    assert got == [200, 409], got


async def test_a_retired_member_comes_back(hub):  # noqa: F811
    w = await world(hub)
    await w.team("alpha")
    who = "alpha-engineer-1"
    old = w.tokens[who]
    assert (await w.form("/alpha/member/remove", node=who, confirm="yes")).status_code == 200
    assert await w.retire(who) == 200
    await w.host()
    r = await w.api("POST", f"/v1/dm/{who}/messages", w.tokens["alpha-lead-1"], json={"body": "there?"})  # fmt: skip
    assert r.status_code == 404 and f"{who} was retired on " in r.text, r.text
    chart = (await w.web.get("/dashboard/fragments/teams/alpha/hierarchy", headers=HX)).text
    assert 'data-qa="team-retired"' in chart and who in chart

    r = await w.form("/alpha/member/back", node=who)
    assert r.status_code == 200, r.text
    await w.host()
    assert await w.teams_of(who) == ["alpha"]
    assert await w.works(w.tokens[who]) == 200
    assert await w.works(old) == 401  # old tokens stay dead
    r = await w.form("/alpha/member/back", node=who)
    assert r.status_code == 404  # only somebody who was retired


async def test_an_archived_team_comes_back(hub):  # noqa: F811
    w = await world(hub)
    await w.team("alpha")
    ids = ["alpha-lead-1", "alpha-engineer-1", "alpha-engineer-2"]
    assert (await w.form("/alpha/remove", kind="archive", confirm="yes")).status_code == 200
    for aid in ids:
        assert await w.retire(aid) == 200
    await w.host()
    assert (await w.row("SELECT status FROM teams WHERE id='alpha'"))["status"] == "archived"
    note = (await w.web.get("/dashboard/fragments/teams/alpha/hierarchy", headers=HX)).text
    assert 'data-qa="team-back-form"' in note

    r = await w.form("/alpha/back")
    assert r.status_code == 200, r.text
    run = await w.row("SELECT action FROM provision_runs WHERE team_id='alpha' AND step='_run' ORDER BY rowid DESC LIMIT 1")  # fmt: skip
    assert run["action"] == "create"
    await w.host()
    for aid in ids:
        assert await w.teams_of(aid) == ["alpha"]
        assert await w.works(w.tokens[aid]) == 200
    room = await w.row("SELECT archived_at FROM rooms WHERE id=(SELECT room_id FROM teams WHERE id='alpha')")  # fmt: skip
    assert room["archived_at"] is None


async def test_a_stop_goes_with_the_member(hub):  # noqa: F811
    w = await world(hub)
    await w.team("alpha")
    await w.team("beta", members=LEAD_ONLY)
    who = "alpha-engineer-1"
    assert (await w.form(f"/alpha/member/stop?node={who}")).status_code == 200
    await w.host()
    assert (await w.form("/alpha/member/move", node=who, to="beta")).status_code == 200
    assert who in await teams.stopped_members(hub.db, "beta")  # before the host has done anything
    came = await w.row(
        "SELECT detail FROM provision_runs WHERE team_id='beta' AND action='edit' AND step='_run' AND state='requested'"
    )
    assert json.loads(came["detail"])["options"] == {"arrived": who, "stopped": True}
    await w.host()
    assert (await w.form(f"/beta/member/resume?node={who}")).status_code == 200
    await w.host()
    assert who not in await teams.stopped_members(hub.db, "beta")
    # back again: what the first team once remembered counts no more
    assert (await w.form("/beta/member/move", node=who, to="alpha")).status_code == 200
    await w.host()
    assert who not in await teams.stopped_members(hub.db, "alpha")


async def test_a_cloud_member_stays_one_where_it_moves(hub, monkeypatch):  # noqa: F811
    monkeypatch.setattr(cloud_members, "ON", True)
    w = await world(hub)
    await w.team("alpha")
    await w.team("beta", members=LEAD_ONLY)
    chat = "shed-chat"
    await agents.create_permanent(hub.db, "test", id=chat, kind="chatgpt", tier="public", scopes=["hub:read", "hub:send"])  # fmt: skip
    w.tokens[chat] = "none: no host runs it"
    body = {"agent_id": chat, "role_title": "Cloud engineer", "role_key": "engineer", "model": "m", "parent_agent_id": "alpha-lead-1"}  # fmt: skip
    r = await w.api("POST", "/v1/teams/alpha/members", json=body)
    assert r.status_code == 201, r.text
    assert (await w.form("/alpha/member/move", node=chat, to="beta")).status_code == 200
    await w.host()

    async def in_room(team: str) -> bool:
        sql = "SELECT 1 FROM members m JOIN teams t ON t.room_id=m.room_id WHERE t.id=? AND m.agent_id=?"
        return await w.row(sql, team, chat) is not None

    assert await cloud_members.is_member(hub.db, chat, "beta")
    assert await in_room("beta") and not await in_room("alpha")
    assert (await w.api("DELETE", f"/v1/teams/beta/members/{chat}")).status_code == 204
    await w.host()
    assert (await w.form("/beta/member/back", node=chat)).status_code == 200
    assert await cloud_members.is_member(hub.db, chat, "beta") and await in_room("beta")
    # its connection was revoked meanwhile: bringing it back does not open that again
    assert (await w.api("DELETE", f"/v1/teams/beta/members/{chat}")).status_code == 204
    await w.host()
    async with hub.db.write() as c:
        await c.execute("UPDATE agents SET revoked_at='2027-01-01T00:00:00.000Z' WHERE id=?", (chat,))  # fmt: skip
    assert (await w.form("/beta/member/back", node=chat)).status_code == 200
    got = await w.row("SELECT revoked_at FROM agents WHERE id=?", chat)
    assert got["revoked_at"] and not await cloud_members.is_member(hub.db, chat, "beta")
