"""Item 9 and 35: what is shown follows the setting it comes from."""

from __future__ import annotations

from hub.config import Settings
from hub.console import timefmt
from hub.rules import schedule
from hub.teams import service
from tests.auth.conftest import hub  # noqa: F401
from tests.hub.test_leftovers import _team
from tests.teams.test_teams_mcp import OWNER


def test_new_schedules_and_the_rules_form_follow_the_hubs_zone(monkeypatch):
    monkeypatch.setenv("HUB_WAKE_TIMEZONE", "Europe/Berlin")
    window = schedule.Window(frozenset({0}), "09:00", "10:00")
    assert window.tz == "Europe/Berlin" and timefmt.zone_words() == "Berlin time"
    monkeypatch.setenv("HUB_WAKE_TIMEZONE", "America/Chicago")
    assert timefmt.zone_words() == "Central time"


async def test_a_teams_own_room_takes_its_new_name_and_a_renamed_room_is_left(hub):  # noqa: F811
    await _team(hub)
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO rooms(id, kind, name, created_at) VALUES ('room-x', 'group', 'Team room: Crew', '')"
        )
        await c.execute("UPDATE teams SET name='Crew', room_id='room-x' WHERE id='agent-hub'")

    async def name() -> str:
        return (await hub.db.fetchone("SELECT name FROM rooms WHERE id='room-x'"))["name"]

    await service.update_team(hub.db, None, OWNER, "agent-hub", name="Deck hands")
    assert await name() == "Team room: Deck hands"
    async with hub.db.write() as c:
        await c.execute("UPDATE rooms SET name='Our corner' WHERE id='room-x'")
    await service.update_team(hub.db, None, OWNER, "agent-hub", name="Riggers")
    assert await name() == "Our corner"


def test_quiet_hours_are_in_the_hubs_zone_unless_given_their_own():
    follows = Settings(_env_file=None, wake_timezone="Europe/Berlin")  # type: ignore[call-arg]
    assert follows.attention_tz == "Europe/Berlin"
    own = Settings(_env_file=None, wake_timezone="Europe/Berlin", attention_tz="Asia/Tokyo")  # type: ignore[call-arg]
    assert own.attention_tz == "Asia/Tokyo"
