"""IDEA-CHAIN: a note is followed to "done". What the pad says, and what happens by itself when a card stands still."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from tests.scratch.conftest import HIM

NOW = datetime(2026, 12, 31, 9, tzinfo=UTC)
LATER = NOW + timedelta(minutes=3)


async def sql(pad, q: str, *args) -> None:
    async with pad.db.write() as c:
        await c.execute(q, args)


async def test_a_note_for_a_stopped_team_is_a_question_not_a_card_nobody_reads(pad):
    await sql(pad, "UPDATE teams SET status='stopped' WHERE id='build'")
    await pad.add(HIM, "the settings page jumps", NOW)
    await pad.turn(LATER)
    (n,) = await pad.notes(LATER)
    assert n.state == "ask" and not n.routes[0].task_id
    assert "Build is stopped" in n.routes[0].why and n.routes[0].guesses[0][0] == "team:build"
    # his word wins: he may give it to them all the same
    await pad.choose(HIM, n.routes[0].id, "team:build", LATER)
    assert (await pad.notes(LATER))[0].routes[0].task_id
