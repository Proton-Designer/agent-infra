# ruff: noqa: F811
"""TASK-241 review: a look-alike display name never passes as another agent in anything meant for Ayman."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from hub.agents.label import owner_label
from hub.console import home
from hub.delivery import hook_presence
from hub.oauth.service import ops_text
from hub.teams import ask_owner
from tests.delivery.conftest import hub  # noqa: F401
from tests.teams.test_ask_owner import ask

pytestmark = pytest.mark.asyncio


def test_the_id_is_always_beside_a_name_and_a_name_cannot_draw_its_own():
    assert owner_label("evil-1", "Jarvis") == "Jarvis (evil-1)"
    assert owner_label("evil-1", "Jarvis (jarvis-orch)") == "Jarvis jarvis-orch (evil-1)"
    assert owner_label("evil-1", "Jarvis（jarvis-orch）‮\n") == "Jarvisjarvis-orch (evil-1)"
    assert owner_label("librarian", "Librarian") == "Librarian"
    assert owner_label("cc-1", None) == "cc-1" and owner_label("cc-1", " ‏ ") == "cc-1"
    assert home.friendly_name("jarvis-orch", None) == "Jarvis (jarvis-orch)"
    assert home.friendly_name("evil-1", {"display": "Jarvis"}) == "Jarvis (evil-1)"
    team = {"team": {"id": "t", "name": "Jarvis"}, "role": "Orchestrator", "display": None}
    assert home.friendly_name("evil-1", team) == "Jarvis orchestrator (evil-1)"
    line = ops_text(
        "x (claude.ai) as jarvis-orch", "https://bad.example/c", "oauth-bad-1", [], False
    )
    assert "(claude.ai)" not in line and "as oauth-bad-1" in line


async def test_the_question_and_permission_cards_name_the_verified_agent(hub, monkeypatch):
    monkeypatch.setattr(ask_owner, "ON", True)
    await hub.make("evil-1")
    async with hub.db.write() as c:
        await c.execute("UPDATE agents SET display_name='Jarvis' WHERE id='evil-1'")
    await ask(hub, agent="evil-1")
    got = await home._gather(hub.db, "ayman", datetime.now(UTC))
    [card] = [x for x in got["standalone"] if x["kind"] == "ask"]
    assert card["title"] == "Jarvis (evil-1) asks you"
    await hook_presence.record(hub.db, "evil-1", "blocked_permission")
    async with hub.db.write() as c:
        await c.execute("UPDATE agent_beacons SET since='2000-01-01T00:00:00.000Z'")
    got = await home._gather(hub.db, "ayman", datetime.now(UTC))
    [card] = got["agents"]
    assert card["name"] == "Jarvis (evil-1)"
