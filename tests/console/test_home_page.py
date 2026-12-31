"""TASK-171 page half: the new Home (briefing, command bar, cards, live fragments), command routing (jarvis-orch by default, @agent),
snooze/done through the page, owner only, and the old Home kept at /dashboard/activity."""

from __future__ import annotations

import re

import pytest

from hub.console.home_cmd import DEFAULT_TARGET, CommandError, parse_command
from tests.console.test_calm import dm
from tests.console.test_console import HX, client, fake_probe, login
from tests.delivery.conftest import add_message

pytestmark = pytest.mark.asyncio


def test_command_parsing_defaults_to_jarvis_and_routes_at_mentions():
    assert parse_command("what is going on today?") == (DEFAULT_TARGET, "what is going on today?")
    assert DEFAULT_TARGET == "jarvis-orch"
    assert parse_command("@spectre please check the ledger") == (
        "spectre",
        "please check the ledger",
    )
    assert parse_command("  @duet, hello\nsecond line") == ("duet", "hello\nsecond line")
    assert parse_command("@imessage-gtm-tracker-lead-1: any news?") == (
        "imessage-gtm-tracker-lead-1",
        "any news?",
    )
    assert parse_command("mail me@home about it") == (
        DEFAULT_TARGET,
        "mail me@home about it",
    )  # an @ in the middle is just text
    for bad, msg in (
        ("", "Type a message"),
        ("   ", "Type a message"),
        ("@spectre", "Add a message after @spectre"),
        ("@spectre   ", "Add a message"),
    ):
        with pytest.raises(CommandError, match=msg):
            parse_command(bad)


async def page(hub):
    hub.app.state.console_probe = fake_probe()
    return await login(hub)


async def test_home_page_shell_has_the_command_bar_live_regions_and_no_old_clutter(hub):
    await hub.make("spectre", "local")
    c = await page(hub)
    html = (await c.get("/dashboard")).text
    for needle in (
        'id="hm-cmd"',
        "data-composer",
        "data-mentions=",
        "spectre",
        'hx-post="/dashboard/home/command"',
        'id="hm-brief-region"',
        'id="hm-cards-region"',
        'id="hm-reply"',
        "home.css",
        "home.js",
        'id="hm-cards"',  # CONSOLE-TAB-GLITCH: the cards come with the page (the skeleton is only the build-failure fallback)
    ):
        assert needle in html, needle
    assert (
        "launcher" not in html and "kpis" not in html and 'id="feed"' not in html
    )  # the old Home moved to /dashboard/activity
    old = (await c.get("/dashboard/activity")).text
    assert 'id="feed"' in old and "All activity" in old and "← Home" in old


async def test_fragments_render_the_briefing_cards_and_earlier_line_and_are_owner_only(hub):
    c = await page(hub)
    frag = (await c.get("/dashboard/fragments/home")).text
    assert (
        'id="hm-brief"' in frag
        and "Nothing needs you right now." in frag
        and 'id="hm-cards"' in frag
    )
    assert (
        "NEEDS YOU" in frag
        and "DONE TODAY" in frag
        and "hm-tiles" not in frag  # HOME-LAYOUT-A: the counts are pills in the top bar
        and 'href="/dashboard/activity"' in frag
        and "Earlier today" not in frag
    )
    anon = client(hub.app)
    for path in ("/dashboard/fragments/home", "/dashboard/fragments/home/reply"):
        assert (await anon.get(path)).status_code in (302, 303, 401, 403)
    assert (
        await anon.post("/dashboard/home/command", data={"body": "hi"}, headers=HX)
    ).status_code in (302, 303, 401, 403)


async def test_a_waiting_agent_is_one_card_with_actions_and_snooze_and_done_work(hub):
    c = await page(hub)
    await dm(hub, "real1-lead-1", 3)
    await dm(hub, "redteam", 5)  # test traffic: hidden, counted
    frag = (await c.get("/dashboard/fragments/home")).text
    assert (
        frag.count('class="ny-it hm-row"') == 1
        and '<b id="pill-needs" hx-swap-oob="true">1<' in frag
    )  # tile and list agree: one item, once
    assert 'data-key="agent:real1-lead-1"' in frag
    assert (
        ">Answer<" in frag
        and "Remind me tonight" in frag
        and "Tomorrow 9:00" in frag
        and ">Dismiss<" in frag
        and "Open chat" in frag
    )
    # NIGHT-1 item 13: test and system traffic is not a control on Home any more; Settings, System lists it
    assert "events hidden" not in frag and "redteam" not in frag
    system = (await c.get("/dashboard/setup")).text
    kept = system[system.index('data-qa="kept-events"') :]
    assert "redteam" in kept and "kept off “Needs you” on Home" in kept
    seen = re.search(
        r'name="key" value="agent:real1-lead-1"><input type="hidden" name="seen" value="([0-9a-f]+)"',
        frag,
    )
    assert seen
    mine = {"key": "agent:real1-lead-1", "seen": seen[1]}  # the stamp of what the page showed
    r = await c.post("/dashboard/home/snooze", data={**mine, "until": "tonight"}, headers=HX)
    assert (
        r.status_code == 200 and "Nothing needs you right now." in r.text and "1 snoozed" in r.text
    )

    async def show_again() -> None:
        async with hub.db.write() as db:  # a snoozed card has no buttons
            await db.execute("DELETE FROM ui_acks")

    await show_again()
    bad = await c.post("/dashboard/home/snooze", data={**mine, "until": "never"}, headers=HX)
    r2 = await c.post("/dashboard/home/done", data=mine, headers=HX)
    assert r2.status_code == 200
    assert bad.status_code == 422


async def test_command_bar_sends_to_jarvis_by_default_and_to_at_agents_and_shows_the_reply(hub):
    c = await page(hub)
    await hub.make("jarvis-orch", "local")
    await hub.make("spectre", "local")
    r = await c.post("/dashboard/home/command", data={"body": "what needs me today?"}, headers=HX)
    assert (
        r.status_code == 200
        and 'Waiting for <b title="jarvis-orch">Jarvis (jarvis-orch)</b>' in r.text
        and "/dashboard/channels/dm:ayman:jarvis-orch" in r.text
    )
    row = await hub.db.fetchone(
        "SELECT sender_id, body FROM messages WHERE room_id='dm:ayman:jarvis-orch' ORDER BY seq DESC LIMIT 1"
    )
    assert (row["sender_id"], row["body"]) == ("ayman", "what needs me today?")
    r = await c.post(
        "/dashboard/home/command", data={"body": "@spectre check the ledger"}, headers=HX
    )
    assert 'Waiting for <b title="spectre">spectre</b>' in r.text
    row = await hub.db.fetchone(
        "SELECT sender_id, body FROM messages WHERE room_id='dm:ayman:spectre' ORDER BY seq DESC LIMIT 1"
    )
    assert (row["sender_id"], row["body"]) == ("ayman", "check the ledger")
    assert not await hub.db.fetchone(
        "SELECT 1 FROM messages WHERE room_id='dm:ayman:jarvis-orch' AND body LIKE '%ledger%'"
    )
    await add_message(
        hub, "spectre", room="dm:ayman:spectre", body="Ledger checked: all 12 facts hold."
    )
    reply = (await c.get("/dashboard/fragments/home/reply")).text
    assert (
        "spectre</b> replied" in reply
        and "Ledger checked" in reply
        and "Open the conversation" in reply
    )
    await add_message(
        hub,
        "spectre",
        room="dm:ayman:spectre",
        body="## Report\n**23:30**: `hub.db` and __init__ are fine",
    )
    reply = (await c.get("/dashboard/fragments/home/reply")).text
    assert "Report\n23:30: hub.db and __init__ are fine" in reply and "**" not in reply
    for body, msg in (
        ("@nobody hi", "No agent called @nobody"),
        ("@spectre", "Add a message after @spectre"),
        ("", "Type a message first"),
    ):
        r = await c.post("/dashboard/home/command", data={"body": body}, headers=HX)
        assert r.status_code == 200 and msg in r.text and 'class="hm-reply err"' in r.text


async def test_command_to_a_missing_jarvis_orch_says_so(hub):
    c = await page(hub)
    r = await c.post("/dashboard/home/command", data={"body": "hello"}, headers=HX)
    assert "not available on this hub" in r.text
