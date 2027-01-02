"""IDEA-CHAIN: a note is followed to "done". What the pad says, and what happens by itself when a card stands still."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from hub.console import blocker_pass
from hub.console.scratch_router import _row
from hub.rooms.errors import HubError
from hub.scratch import follow
from hub.teams import pipeline
from tests.scratch.conftest import HIM, answer

NOW = datetime(2026, 12, 31, 9, tzinfo=UTC)
LATER = NOW + timedelta(minutes=3)


async def handed(pad) -> tuple[str, str]:
    """A note that became a card of the build team: (note id, card id)."""
    note = await pad.add(HIM, "the settings page jumps", NOW)
    await pad.turn(LATER)
    (route,) = (await pad.notes(LATER))[0].routes
    assert route.task_id
    return note, route.task_id


async def shown(pad, at: datetime = LATER) -> dict:
    return _row((await pad.notes(at))[0], at)


async def teammate(pad) -> None:
    await pad.hub.make("build-eng", scopes=["hub:read", "hub:send", "hub:tasks"])
    async with pad.db.write() as c:
        await c.execute("INSERT INTO members(room_id, agent_id, role, joined_at) VALUES ('r-build','build-eng','member','2026-12-31')")  # fmt: skip
        await c.execute(
            "INSERT INTO team_members(team_id, agent_id, role_title, role_key, model, effort, position, added_at)"
            " VALUES ('build','build-eng','Engineer','eng','sonnet','high',1,'2026-12-31')"
        )


async def sql(pad, q: str, *args) -> None:
    async with pad.db.write() as c:
        await c.execute(q, args)


async def test_the_pad_says_done_when_every_task_of_a_note_is_done(pad):
    _, card = await handed(pad)
    assert (await shown(pad))["word"] == "Handed out"
    await sql(pad, "UPDATE tasks SET state='completed' WHERE message_id=?", card)
    got = await shown(pad)
    assert (got["word"], got["tone"]) == ("Done", "ok")


async def test_a_note_whose_work_is_not_finished_stays_on_the_pad(pad):
    _, card = await handed(pad)
    week = LATER + timedelta(days=7)
    assert len(await pad.notes(week)) == 1
    # it is done a week later: it shows as done for two days, then leaves
    at = week.isoformat().replace("+00:00", "Z")
    await sql(pad, "UPDATE tasks SET state='completed', updated_at=? WHERE message_id=?", at, card)
    assert (await shown(pad, week + timedelta(days=1)))["word"] == "Done"
    assert await pad.notes(week + timedelta(days=3)) == []


async def test_a_task_that_waits_says_on_whom(pad):
    _, card = await handed(pad)
    lead = pad.hub.app.state
    ctx = HIM.__class__("build-lead", "sdk_worker", "local", "permanent", None, HIM.scopes, "t")
    await pipeline.block_task(pad.db, lead, ctx, card, "agent", "solo", "needs figures")
    got = await shown(pad)
    assert (got["word"], got["routes"][0]["stage"]) == ("Blocked", "Blocked on solo")
    await pipeline.unblock_task(pad.db, lead, ctx, card)
    await pipeline.block_task(pad.db, lead, ctx, card, "owner", "ayman", "needs a password")
    got = await shown(pad)
    assert (got["word"], got["routes"][0]["stage"], got["tone"]) == (
        "Needs you",
        "Waits for you",
        "warn",
    )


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


# ------------------------------------------------------------------------------------------------ a card nobody picks up
async def rings(pad, to: str) -> int:
    r = await pad.db.fetchone(
        "SELECT COUNT(*) AS n FROM messages m JOIN members x ON x.room_id=m.room_id AND x.agent_id=? JOIN rooms r ON r.id=m.room_id"
        " AND r.kind='dm' WHERE json_extract(m.data,'$.kind')='pad_waits'",
        (to,),
    )
    return r["n"]


async def holder(pad, card: str) -> str:
    return (
        await pad.db.fetchone("SELECT assignee_id AS a FROM tasks WHERE message_id=?", (card,))
    )["a"]


async def test_with_the_switch_off_nothing_happens_to_a_card_that_stands_still(pad):
    _, card = await handed(pad)
    await teammate(pad)
    for hours in (1, 2, 3):
        await follow.turn(pad.db, pad.state, datetime.now(UTC) + timedelta(hours=hours))
    assert (await rings(pad, "build-lead"), await holder(pad, card)) == (0, "build-lead")


async def test_a_card_nobody_picks_up_is_rung_again_then_goes_to_a_teammate_then_to_ayman(pad):
    _, card = await handed(pad)
    await teammate(pad)
    await sql(
        pad, "INSERT INTO hub_state(key, value, updated_at) VALUES (?, 'on', '')", follow.MODE_KEY
    )
    start = datetime.now(UTC)

    async def at(minutes: int) -> None:
        for _ in range(2):  # a second look changes nothing
            await follow.turn(pad.db, pad.state, start + timedelta(minutes=minutes))

    await at(follow.AGAIN_MIN - 1)
    assert await rings(pad, "build-lead") == 0
    await at(follow.AGAIN_MIN + 1)
    assert await rings(pad, "build-lead") == 1
    await at(2 * follow.AGAIN_MIN + 2)
    assert await holder(pad, card) == "build-eng"
    assert "Not picked up" not in (await shown(pad))["routes"][0]["stage"]
    await at(3 * follow.AGAIN_MIN + 3)
    assert await rings(pad, "build-eng") == 1
    await at(4 * follow.AGAIN_MIN + 4)
    got = await shown(pad)
    assert (got["word"], got["routes"][0]["stage"]) == ("Needs you", "Not picked up")
    told = await pad.db.fetchall(
        "SELECT body FROM messages WHERE sender_id='system' AND body LIKE '%scratch pad%'"
    )
    assert len(told) == 1
    await at(9 * follow.AGAIN_MIN)
    assert (await rings(pad, "build-lead"), await rings(pad, "build-eng")) == (1, 1)


async def test_own_work_handed_in_with_nobody_named_to_check_is_rung_once(pad):
    _, card = await handed(pad)
    await sql(
        pad, "INSERT INTO hub_state(key, value, updated_at) VALUES (?, 'on', '')", follow.MODE_KEY
    )
    await sql(pad, "UPDATE tasks SET state='review' WHERE message_id=?", card)
    for minutes in (follow.AGAIN_MIN + 1, 5 * follow.AGAIN_MIN):
        await follow.turn(pad.db, pad.state, datetime.now(UTC) + timedelta(minutes=minutes))
    assert await rings(pad, "build-lead") == 1


# ------------------------------------------------------------------------------------------------ the second try
async def test_the_chain_switch_turns_the_second_try_on_unless_that_was_switched_off(pad):
    assert await blocker_pass.mode(pad.db) == "shadow"
    await sql(
        pad, "INSERT INTO hub_state(key, value, updated_at) VALUES (?, 'on', '')", follow.MODE_KEY
    )
    assert await blocker_pass.mode(pad.db) == "on"
    await sql(
        pad, "INSERT INTO hub_state(key, value, updated_at) VALUES ('blocker_pass_mode', 'off', '')"
    )
    assert await blocker_pass.mode(pad.db) == "off"


async def test_the_second_try_is_never_given_to_the_one_who_is_stuck(pad):
    _, card = await handed(pad)
    ctx = HIM.__class__("build-lead", "sdk_worker", "local", "permanent", None, HIM.scopes, "t")
    await pipeline.block_task(
        pad.db, pad.state, ctx, card, "owner", "ayman", "somebody has to look"
    )
    seen = []

    class Haiku:
        async def ask(self, case):
            seen.append({k for k, _, _ in case.who})
            return []

    pad.state.blocker_haiku = Haiku()
    await blocker_pass.sort_one(pad.db, pad.state, datetime.now(UTC))
    assert seen and "agent:solo" in seen[0] and not {"team:build", "agent:build-lead"} & seen[0]


# ------------------------------------------------------------------------------------------------ a hand-over that is refused
async def test_giving_a_note_to_somebody_who_cannot_take_it_says_so(pad):
    pad.haiku.says = [answer(sure=False)]
    await pad.add(HIM, "the settings page jumps", NOW)
    await pad.turn(LATER)
    (route,) = (await pad.notes(LATER))[0].routes
    await sql(pad, "UPDATE teams SET room_id=NULL WHERE id='build'")
    with pytest.raises(HubError, match="could not go there.*no room"):
        await pad.choose(HIM, route.id, "team:build", LATER)
    assert (await pad.notes(LATER))[0].state == "ask"
