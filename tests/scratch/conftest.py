"""The real app, a team with a lead, an agent of its own, and a Haiku that answers what the test says."""

from __future__ import annotations

from typing import Any

import pytest

from hub.auth import scopes as sc
from hub.auth.deps import AuthContext
from hub.scratch.router import Question
from hub.scratch.service import Pad
from tests.delivery.conftest import hub  # noqa: F401

HIM = AuthContext("ayman", "human", "owner", "permanent", None, sc.ALL_SCOPES, "console")


def answer(**said: Any) -> dict[str, Any]:
    return {
        "kind": "task", "title": "Fix the settings page", "part": "", "to": "team:build", "project_id": None, "sure": True,
        "guesses": [], "why": "The hub's console is theirs",
    } | said  # fmt: skip


class Haiku:
    def __init__(self) -> None:
        self.says: list[Any] = [answer()]
        self.asked: list[Question] = []
        self.fails: Exception | None = None

    async def ask(self, q: Question) -> list[Any]:
        self.asked.append(q)
        if self.fails:
            raise self.fails
        return self.says


@pytest.fixture
async def pad(hub):  # noqa: F811
    await hub.make("build-lead", scopes=["hub:read", "hub:send", "hub:tasks"])
    await hub.make("solo", scopes=["hub:read", "hub:send", "hub:tasks"])
    at = "2026-12-31T00:00:00.000Z"
    async with hub.db.write() as c:
        await c.execute("INSERT INTO rooms(id, name, kind, created_by, created_at) VALUES ('r-build','team-build','group','ayman',?)", (at,))  # fmt: skip
        for who in ("ayman", "build-lead"):
            await c.execute("INSERT INTO members(room_id, agent_id, role, joined_at) VALUES ('r-build',?,'member',?)", (who, at))  # fmt: skip
        await c.execute(
            "INSERT INTO teams(id, name, color, purpose, kind, host, room_id, lead_agent_id, policies, status, created_by, created_at, updated_at)"
            " VALUES ('build','Build','blue','builds the hub','claude_code','mini','r-build','build-lead','{}','running','ayman',?,?)",
            (at, at),
        )  # fmt: skip
        await c.execute(
            "INSERT INTO team_members(team_id, agent_id, role_title, role_key, model, effort, position, added_at)"
            " VALUES ('build','build-lead','Team lead','lead','opus','high',0,?)",
            (at,),
        )  # fmt: skip
    haiku = Haiku()

    async def free() -> bool:
        return False

    p = Pad(hub.db, hub.app.state, ["/a", "/b"], lambda account: haiku, busy=free)
    p.haiku, p.hub = haiku, hub  # type: ignore[attr-defined]
    return p
