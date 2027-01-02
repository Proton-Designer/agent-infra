"""Item 9 and 35: what is shown follows the setting it comes from."""

from __future__ import annotations

from hub.config import Settings
from hub.console import timefmt
from hub.rules import schedule
from hub.teams import service
from tests.auth.conftest import hub  # noqa: F401
from tests.console.test_console import fake_probe, login
from tests.console.test_teams_db import make_team
from tests.teams.test_teams_mcp import OWNER


def test_new_schedules_and_the_rules_form_follow_the_hubs_zone(monkeypatch):
    monkeypatch.setenv("HUB_WAKE_TIMEZONE", "Europe/Berlin")
    window = schedule.Window(frozenset({0}), "09:00", "10:00")
    assert window.tz == "Europe/Berlin" and timefmt.zone_words() == "Berlin time"
    monkeypatch.setenv("HUB_WAKE_TIMEZONE", "America/Chicago")
    assert timefmt.zone_words() == "Central time"


async def test_a_renamed_team_is_shown_by_its_new_name_and_its_room_keeps_its_address(hub):  # noqa: F811
    """The room is made the way every team's is (service.create_team), not by hand."""
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    await make_team(c)

    async def room() -> tuple[str, str]:
        r = await hub.db.fetchone("SELECT r.name, r.topic FROM rooms r JOIN teams t ON t.room_id=r.id WHERE t.id='real1'")  # fmt: skip
        return r["name"], r["topic"]

    assert await room() == ("team-real1", "Team room: Real One")
    await service.update_team(hub.db, None, OWNER, "real1", name="Deck hands")
    assert await room() == ("team-real1", "Team room: Deck hands")
    rid = (await hub.db.fetchone("SELECT room_id FROM teams WHERE id='real1'"))["room_id"]
    page = (await c.get(f"/dashboard/channels/{rid}")).text  # the list and the open room
    # the label is the team's name alone (a phone has no room for more); what it is stands in the small line under it
    assert '<h2 class="cp-name">Deck hands</h2>' in page and "· Team room<" in page
    assert '<b class="ctitle">Deck hands</b>' in page and "Team room: Deck hands</b>" not in page
    async with hub.db.write() as w:
        await w.execute("UPDATE rooms SET topic='Our corner' WHERE name='team-real1'")
    await service.update_team(hub.db, None, OWNER, "real1", name="Riggers")
    assert await room() == ("team-real1", "Our corner")


def test_quiet_hours_are_in_the_hubs_zone_unless_given_their_own():
    follows = Settings(_env_file=None, wake_timezone="Europe/Berlin")  # type: ignore[call-arg]
    assert follows.attention_tz == "Europe/Berlin"
    own = Settings(_env_file=None, wake_timezone="Europe/Berlin", attention_tz="Asia/Tokyo")  # type: ignore[call-arg]
    assert own.attention_tz == "Asia/Tokyo"
