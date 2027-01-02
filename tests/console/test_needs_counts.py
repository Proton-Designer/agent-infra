"""NIGHT-18: Needs you holds what asks him something, and the Chat badge and the chat list show one and the same number: messages
to him or naming him."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from hub.console import chat, needs_card
from hub.console import service as console_service
from tests.console.test_console import login
from tests.delivery.conftest import add_message, hub  # noqa: F401


async def room(hub, rid: str, *members: str, kind: str = "dm") -> str:  # noqa: F811
    async with hub.db.write() as c:
        await c.execute(
            "INSERT OR IGNORE INTO rooms(id, name, kind, created_by, created_at, post_policy, invite_policy) VALUES (?,?,?,'ayman','2026-01-01T00:00:00.000Z','all','admins')",
            (rid, None if kind == "dm" else rid, kind),
        )  # fmt: skip
        for m in members:
            await c.execute("INSERT OR IGNORE INTO members(room_id, agent_id, role, joined_at, notify) VALUES (?,?,'member','2026-01-01T00:00:00.000Z','all')", (rid, m))  # fmt: skip
    return rid


async def dm(hub, who: str) -> str:  # noqa: F811
    await hub.make(who)
    return await room(hub, f"dm:ayman:{who}", "ayman", who)


async def asking(hub) -> set[str]:  # noqa: F811
    """Whom Needs you asks him to answer."""
    card = await needs_card.build(hub.db, hub.app.state, "ayman", datetime.now(UTC))
    return {r["key"].removeprefix("agent:") for r in card["rows"] if r["kind"] == "answer"}


async def test_a_plain_answer_to_him_is_nothing_to_answer_and_anything_that_asks_stays(hub):  # noqa: F811
    said = {
        "quick": "Yes, I got it. I am online and idle.",
        "asks": "Got it. Shall the lamp be green?",
        "wants": "Got it, I need the key to go on.",
        "tells-him": "Done, the window on your desk is open.",
        "long": "Got it.\n\n- the lamp is green\n- the door is shut",
    }
    for who, text in said.items():
        r = await dm(hub, who)
        await add_message(hub, "ayman", room=r, body="did this arrive")
        await add_message(hub, who, room=r, body=text)
    r = await dm(hub, "unasked")  # nothing of his before it: it answers nothing
    await add_message(hub, "unasked", room=r, body="The build is done.")
    assert await asking(hub) == {"asks", "wants", "tells-him", "long", "unasked"}


async def test_a_later_word_is_not_an_answer_and_one_question_keeps_the_row(hub):  # noqa: F811
    r = await dm(hub, "later")
    his, _ = await add_message(hub, "ayman", room=r, body="start it")
    async with hub.db.write() as c:
        await c.execute("UPDATE messages SET created_at='2026-01-01T00:00:00.000Z' WHERE id=?", (his,))  # fmt: skip
    await add_message(hub, "later", room=r, body="The lamp is green.")
    r = await dm(hub, "mixed")
    await add_message(hub, "ayman", room=r, body="start it")
    await add_message(hub, "mixed", room=r, body="Which lamp?")
    await add_message(hub, "mixed", room=r, body="Started.")
    r = await dm(
        hub, "threaded"
    )  # answered hours later, in the thread of his message: still only an answer
    his, _ = await add_message(hub, "ayman", room=r, body="are you there")
    reply, _ = await add_message(hub, "threaded", room=r, body="Yes, I am.")
    async with hub.db.write() as c:
        await c.execute("UPDATE messages SET created_at='2026-01-01T00:00:00.000Z' WHERE id=?", (his,))  # fmt: skip
        await c.execute("UPDATE messages SET thread_root=? WHERE id=?", (his, reply))
    assert await asking(hub) == {"later", "mixed"}


async def test_the_badge_and_the_chat_list_show_one_number(hub):  # noqa: F811
    r = await dm(hub, "pal")
    await add_message(hub, "pal", room=r, body="one for you")
    await hub.make("w1")
    g = await room(hub, "garden", "ayman", "pal", "w1", kind="channel")
    for n in range(3):
        await add_message(hub, "w1", room=g, body=f"between us {n}")
    await add_message(hub, "w1", room=g, body="@ayman look", mentions=["ayman"])
    assert await console_service.unread_for_him(hub.db, "ayman") == {r: 1, g: 1}
    view = await chat.chat_view(hub.db, "ayman")
    assert (view["his"], view["between"], view["unread"]) == (
        2,
        3,
        5,
    )  # unread: everything, as before
    page = (await (await login(hub)).get("/dashboard/channels")).text
    assert 'data-qa="cl-unread">2<' in page and "3 between agents" in page
    assert '<b class="badge-n quiet" title="unread messages">2</b>' in page


def test_an_agents_own_none_from_you_is_no_ask_in_that_message_only():
    """NEW-HOME: an hourly report that only points at the open question is not a second question."""
    from hub.console.answerable import asks_now

    for said in (
        "- **From you:** only the open question about the trial, until 22:39. No answer means it stays closed.",
        "- **From you:** only the open question about the trial. With no answer by 22:39, it stays closed.",
        "- From you: only the one open question in your console, the short trial with an agent. No answer means it stays closed.",
        "- From you: nothing right now. I'll write when it is done.",
        "**From you:** nothing.",
        "Nothing is needed from you tonight.",
    ):
        assert not asks_now(said), said
    # what it does ask for is still asked, also in the same line
    for said in (
        "From you, when you're at the Mini: sign in to the host.",
        "From you: nothing yet, but can you approve the release tonight?",
        "From you: nothing except this: please restart it.",
        "From you: nothing urgent; which colour?",
        "Nothing is needed from you now except your OK on the cost?",
        "From you: only the open question, and also please sign in.",
        "From you: nothing on the portal. Which day suits you?",
    ):
        assert asks_now(said), said


@pytest.mark.parametrize(
    "first, later",
    [
        (
            "Needs you: the two windows on the Mini, tonight or tomorrow.",
            "Tonight nothing is needed from you.",
        ),
        (
            "May I try an outside agent for 15 minutes?",
            "**From you:** only the open question about the trial.",
        ),
    ],
)
async def test_a_later_report_never_takes_an_earlier_question_off_home(hub, first, later):  # noqa: F811
    from hub.console.answerable import split
    from tests.console.test_calm import dm

    await hub.make("pal")
    room = await dm(hub, "pal", 0, make=False)
    async with hub.db.write() as c:
        for n, body in enumerate((first, later)):
            await c.execute(
                "INSERT INTO messages(id, room_id, sender_id, kind, body, created_at) VALUES (?,?,'pal','text',?,'2026-12-31T12:00:00.000Z')",
                (f"01SAY{n:021}", room, body),
            )
    row = {"type": "agent", "key": "agent:pal", "title": "x", "message": ""}
    assert [r["title"] for r in (await split(hub.db, "ayman", [row])).answer] == [first]


def test_an_open_offer_is_not_a_question():
    """NEW-HOME: "if something is off, tell me" stood on Home for two days as a thing to answer."""
    from hub.console.answerable import asks

    for said in (
        "The first pictures are ready. If something in this direction bothers you, tell me now, it is cheap to change.",
        "Projects are live. Anything that looks wrong or is missing: just say it, it goes into the next update.",
        "- If you want it in blue, say so.",
        "If something looks wrong or is missing, write it to me in one line, a picture is enough.",
    ):
        assert not asks(said), said
    for said in (
        "If you want it in blue, shall I say so?",
        "If it is fine, tell me and confirm the date.",
        "If you have a minute, sign in and tell me what you see.",
        "Tell me which day suits you.",
        "If something bothers you, tell me. Which colour?",
    ):
        assert asks(said), said
