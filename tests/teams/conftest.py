from __future__ import annotations

from typing import Any

from hub.teams import directives as dirs
from tests.delivery.conftest import hub  # noqa: F401  (re-export the fixture)

MEMBERS = [
    {"key": "lead", "role_title": "Team lead", "role_key": "lead", "model": "opus"},
    {"key": "e1", "role_title": "Engineer", "role_key": "engineer", "model": "sonnet", "parent_key": "lead"},
    {"key": "e2", "role_title": "Engineer", "role_key": "engineer", "model": "sonnet", "parent_key": "lead", "effort": "high"},
]  # fmt: skip
WORK = ["hub:read", "hub:send", "hub:tasks"]
LEAD_SCOPES = [*WORK, "hub:rooms", "hub:directives"]


def spec(**kw: Any) -> dict[str, Any]:
    return {"id": "kg2", "name": "Knowledge Graph 2.0", "color": "violet", "host": "mini", "home_dir": "/Users/x/dev/kg2", "members": MEMBERS, **kw}  # fmt: skip


class Team:
    """A provisioned-looking team: agents exist, room synced, outsiders and a director for the matrix."""

    def __init__(self, hub: Any, tok: dict[str, str]) -> None:
        self.hub, self.tok = hub, tok

    def h(self, who: str) -> dict[str, str]:
        return self.hub.h(self.tok[who])

    async def call(self, who: str, method: str, path: str, **kw: Any):
        return await self.hub.client.request(method, path, headers=self.h(who), **kw)


async def make_team(
    hub: Any, team_id: str = "kg2", name: str = "Knowledge Graph 2.0", **kw: Any
) -> Team:
    tok = {"owner": hub.admin}
    for who, scopes in (("lead", LEAD_SCOPES), ("e1", WORK), ("e2", WORK)):
        tok[who] = await hub.make(
            f"{team_id}-{'lead' if who == 'lead' else 'engineer'}-{1 if who != 'e2' else 2}",
            scopes=scopes,
        )
    if "outsider" not in hub.__dict__.setdefault("_made", set()):
        hub._made.add("outsider")
        tok["outsider"] = await hub.make("outsider", scopes=WORK)
        tok["director"] = await hub.make("director", scopes=[*WORK, "hub:directives", "hub:teams"])
        tok["lead_b"] = await hub.make(
            "zz-lead-1", scopes=LEAD_SCOPES
        )  # lead of ANOTHER team: hub:directives, never hub:teams
        from hub.agents import service

        tok["admin"] = (
            await service.create_permanent(
                hub.db,
                "test",
                id="adm",
                kind="sdk_worker",
                tier="owner",
                scopes=[*WORK, "admin"],
                allow_owner=True,
            )
        ).token  # admin is only holdable by the owner tier
        tok["noscope"] = await hub.make("noscope", scopes=["hub:read"])
    t = Team(hub, tok)
    s = spec(id=team_id, name=name, **kw)
    r = await t.call("owner", "POST", "/v1/teams", json=s)
    assert r.status_code == 201, r.text
    ids = [m["agent_id"] for m in r.json()["team"]["members"]]
    assert ids == [f"{team_id}-lead-1", f"{team_id}-engineer-1", f"{team_id}-engineer-2"], ids
    r = await t.call("owner", "POST", f"/v1/teams/{team_id}/room/sync")
    assert r.status_code == 200, r.text
    return t


__all__ = ["dirs", "hub", "make_team", "spec"]
