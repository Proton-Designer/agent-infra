"""NIGHT-3, item 1: the scratch pad on Home as a page: Ayman's session only, hostile words stay words, refusals say why there."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from tests.console.test_console import HX, client
from tests.console.test_home_next import EVIL, c, plain  # noqa: F401

URL = "/dashboard/home-next/pad"


async def press(c, path, **data):  # noqa: F811
    token = c.cookies.get("hub_csrf") or ""
    return await c.post(URL + path, data=data, headers={**HX, "X-CSRF-Token": token})


async def test_home_shows_the_pad_and_a_note_appears_with_its_time(hub, c):  # noqa: F811
    page = (await c.get("/dashboard/home-next")).text
    assert 'id="pad-form"' in page and 'id="pad-list"' in page
    r = await press(c, "/add", text="buy a new cable")
    assert r.status_code == 200, r.text
    assert "buy a new cable" in r.text and "Goes out in 3 min" in plain(r.text)
    assert "style=" not in r.text


async def test_words_with_markup_are_shown_as_words(hub, c):  # noqa: F811
    r = await press(c, "/add", text=EVIL)
    assert "<img" not in r.text and "&lt;img" in r.text


async def test_an_empty_note_is_refused_in_the_pad(hub, c):  # noqa: F811
    r = await press(c, "/add", text="   ")
    assert r.status_code == 422 and "write something first" in r.text and 'id="pad-list"' in r.text


async def test_hold_edit_send_delete(hub, c):  # noqa: F811
    await press(c, "/add", text="one")
    note = (await hub.app.state.pad.notes(datetime.now(UTC)))[0].id
    assert "Held" in (await press(c, "/note", id=note, do="hold")).text
    assert "two" in (await press(c, "/note", id=note, do="edit", text="two")).text
    assert "Goes out now" in (await press(c, "/note", id=note, do="send")).text
    assert "two" not in (await press(c, "/note", id=note, do="remove")).text
    assert (await press(c, "/note", id=note, do="send")).status_code == 409
    assert (await press(c, "/note", id=note, do="burn")).status_code == 422


async def test_the_time_a_note_waits_can_be_changed(hub, c):  # noqa: F811
    assert (await press(c, "/delay", minutes="10")).status_code == 200
    assert "Goes out in 10 min" in plain((await press(c, "/add", text="x")).text)
    assert (await press(c, "/delay", minutes="7")).status_code == 422


async def test_a_question_offers_the_guesses_and_everybody_else(hub, c):  # noqa: F811
    pad = hub.app.state.pad

    class Haiku:
        async def ask(self, q):
            return [{"kind": "task", "title": "Write it", "part": "", "to": "agent:atlas", "project_id": None, "sure": False,
                     "guesses": [], "why": "two could do it"}]  # fmt: skip

    async def free():
        return False

    pad.make, pad.busy, pad.accounts = lambda a: Haiku(), free, ("/a",)
    await press(c, "/add", text="write it")
    now = datetime.now(UTC) + timedelta(minutes=4)
    await pad.turn(now)
    page = (await c.get(URL, headers=HX)).text
    assert "Who should get this?" in page and "Give it to atlas" in page and "agent:sage" in page
    route = (await pad.notes(now))[0].routes[0].id
    r = await press(c, "/route", id=route, to="agent:sage")
    assert r.status_code == 200 and "sage has it now. Haiku will remember this." in plain(r.text)
    learned = (await c.get(URL + "/lessons", headers=HX)).text
    assert "sage" in learned and "Forget" in learned
    r = await press(c, "/route", id=route, to="back")
    assert "Taken back" in r.text and "Held" in r.text


async def test_nobody_without_the_session_gets_in(hub, c):  # noqa: F811
    async with client(hub.app) as other:
        assert (await other.get(URL)).status_code in (302, 303, 401, 403)
        assert (await other.post(URL + "/add", data={"text": "x"})).status_code in (
            302,
            303,
            401,
            403,
        )
    r = await c.post(URL + "/add", data={"text": "x"}, headers={"X-CSRF-Token": "wrong"})
    assert r.status_code == 403


async def test_a_note_handed_out_is_not_shown_as_a_question_waiting_for_an_answer(hub, c):  # noqa: F811
    from hub.console.home_page import latest_reply
    from hub.scratch.service import HIM
    from hub.teams import project_tasks

    out = await project_tasks.add_project_task(
        hub.db, hub.app.state, HIM, None, "Order it", assignee="atlas"
    )
    await project_tasks.undo_add(hub.db, hub.app.state, HIM, out["id"])
    assert await latest_reply(hub.db, "ayman") is None
