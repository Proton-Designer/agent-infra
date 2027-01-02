# ruff: noqa: F811
"""Item 34: an agent that has ended leaves the chosen speakers by itself, and does not return to them by itself."""

from __future__ import annotations

from hub.agents import service as agents
from hub.auth import scopes as sc
from hub.auth.deps import AuthContext
from hub.trust import service as trust
from tests.teams.conftest import hub  # noqa: F401
from tests.teams.test_member_moves import world

OWNER = AuthContext("ayman", "human", "owner", "permanent", None, frozenset(sc.TIER_MAX_SCOPES["owner"]), "t")  # fmt: skip


async def test_an_ended_agent_leaves_the_speakers_and_stays_out_when_brought_back(hub):
    w = await world(hub)
    await w.team("alpha")
    who, other, past = "alpha-engineer-1", "alpha-engineer-2", "alpha-lead-1"
    await trust.set_speakers(hub.db, OWNER, [who, other, past])

    assert (await w.form("/alpha/member/remove", node=who, confirm="yes")).status_code == 200
    await agents.revoke(hub.db, "ayman", who)
    async with hub.db.write() as c:
        await c.execute("UPDATE agents SET expires_at='2020-01-01T00:00:00.000Z' WHERE id=?", (past,))  # fmt: skip
    assert await trust.speakers(hub.db) == [other]  # revoked, and past its end

    await w.host()
    assert (await w.form("/alpha/member/back", node=who)).status_code == 200
    assert await trust.speakers(hub.db) == [other]  # to be chosen again, if he wants
