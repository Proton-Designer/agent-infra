"""NEEDS-ONE-SOURCE: on a full board the Home, the badge, the morning digest, the widget and the phone say one number."""

from __future__ import annotations

import re
from datetime import UTC, datetime

from hub.console import owner_view, service
from hub.console.waiting import waiting
from hub.delivery import morning
from tests.console.test_calm import dm
from tests.console.test_home_next import c, owner_ctx, project, question  # noqa: F401
from tests.console.test_needs_card import card_task, setup
from tests.delivery.conftest import hub  # noqa: F401

AT = "2027-01-02T09:00:00.000Z"


async def _full_board(hub):  # noqa: F811
    await setup(hub)
    await hub.make("pal")
    await card_task(hub, "Three garden briefs", state="review", poster="ayman")
    await card_task(hub, "Name the newsletter", reason="1. Which name? \n2. Which day?")
    await card_task(hub, "Back up the photos", reason="Plug the disk into the Mac once.")
    await question(hub)
    room = await dm(hub, "pal", 0, make=False)
    await project(hub, "P2", "Book the dentist")
    async with hub.db.write() as cx:
        await cx.execute(
            "INSERT INTO messages(id, room_id, sender_id, kind, body, created_at) VALUES ('01SAY000000000000000000001',?,'pal','text',?,?)",
            (room, "Should the summary go out on Friday?", AT),
        )
        await cx.execute(
            "INSERT INTO scratch_notes(id, text, state, created_at, changed_at, send_at) VALUES ('N1','Order a filter','ask',?,?,?)",
            (AT, AT, AT),
        )
        await cx.execute(
            "INSERT INTO scratch_routes(id, note_id, title, why, state, at) VALUES ('R1','N1','Order a filter','Two could do it.','ask',?)",
            (AT,),
        )


async def test_every_surface_says_the_same_number_on_a_full_board(hub, c):  # noqa: F811
    await _full_board(hub)
    state = hub.app.state
    state.settings.board = "on"
    found = await waiting(hub.db, state, "ayman")
    n = found.count
    assert len(found.decisions) == 5 and len(found.routing) == 2 and n == 7
    home = (await c.get("/dashboard")).text
    assert len(re.findall(r'data-qa="ny-row"', home)) == len(found.decisions)
    assert len(re.findall(r'data-qa="route-row"', home)) == len(found.routing)
    assert re.search(rf'id="nav-needs"[^>]*>{n}<', home)
    assert (
        home.count('data-qa="pad-to-routing"') == 1
    )  # the pad points there, it does not ask twice
    assert (await service.status_bar(hub.db, state, "ayman"))["needs"] == n
    said = await morning.text(hub.db, state, "ayman", 0, datetime.now(UTC))
    assert f"Needs you: {n}" in said
    widget = await owner_view.needs(hub.db, state)
    assert widget["count"] == n
    phone = (await c.get("/dashboard/home-next/phone", headers={"HX-Request": "true"})).text
    assert 'data-say="Seven need you"' in phone
    activity = (await c.get("/dashboard/activity")).text
    assert f"{n} things wait for you on Home" in activity
