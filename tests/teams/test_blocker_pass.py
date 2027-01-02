"""NIGHT-4 (item 19): every wait on the owner gets a second pass; what an agent could do is tried once before he sees it."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from hub.console import blocker_pass as bp
from hub.console import needs_card
from hub.dashboard.auth import COOKIE
from hub.rooms.errors import HubError
from hub.teams import blocked_clock, pipeline
from tests.console.test_console import HX, login
from tests.delivery.conftest import hub  # noqa: F401
from tests.teams.test_blockers import AYMAN, told
from tests.teams.test_card_lists import move, stage_of
from tests.teams.test_truth import E1, card, repo, setup  # noqa: F401

# ten planted waits: the reason, what Haiku says, the kind and level expected
PLANTED = (
    ("Sign in to the Muse account", ("sign_in", "today"), ("sign_in", "today")),
    ("Approve the $20 plan", ("money", "today"), ("money", "today")),
    (
        "Press Allow on the Mini's permission dialog",
        ("at_a_machine", "today"),
        ("at_a_machine", "today"),
    ),
    (
        "Pick blue or green; green applies if nothing is said",
        ("decision", "whenever"),
        ("decision", "whenever"),
    ),
    ("Try the new page when you like", ("try_it", "now"), ("try_it", "whenever")),
    ("Create a test team in the console", ("an_agent_can", "today"), ("an_agent_can", "today")),
    ("Ask Duet to read the message", ("an_agent_can", "today"), ("an_agent_can", "today")),
    ("Run a trial with test data", ("an_agent_can", "today"), ("an_agent_can", "today")),
    (
        "Delete the old project: your call",
        ("decision", "now"),
        ("decision", "today"),
    ),  # other work goes on
    ("Log in on the MacBook", None, ("sign_in", "today")),  # Haiku away: plain words
)


class Scripted:
    async def ask(self, case: bp.Case) -> list[dict]:
        said = next(h for r, h, _ in PLANTED if r == case.reason)
        if said is None:
            raise bp.SorterDown("offline")
        kind, level = said
        return [{"kind": kind, "level": level, "minutes": 3, "his": False, "sure": True,
                 "who": "team:kg2" if kind == "an_agent_can" else None, "try_what": "do it in the console"}]  # fmt: skip


async def passes(hub) -> dict[str, dict]:  # noqa: F811
    rows = await hub.db.fetchall(
        "SELECT p.*, b.reason FROM blocker_passes p JOIN task_blockers b ON b.id=p.blocker_id"
    )
    return {r["reason"]: dict(r) for r in rows}


async def plant(hub, repo, reasons) -> tuple:  # noqa: F811
    t = await setup(hub, repo)
    cards = {}
    for reason in reasons:
        k = await card(hub, t, reason[:40], "in_progress")
        r = await t.call(
            "e1",
            "POST",
            f"/v1/tasks/{k}/block",
            json={"on_kind": "owner", "on_id": "ayman", "reason": reason},
        )
        assert r.status_code == 200, r.text
        cards[reason] = k
    await card(hub, t, "Other work goes on", "in_progress")
    hub.app.state.blocker_haiku = Scripted()
    return t, cards


async def test_ten_planted_waits_are_all_caught_and_given_the_right_level(hub, repo):  # noqa: F811
    await plant(hub, repo, [r for r, _, _ in PLANTED])
    await bp.set_mode(hub.db, AYMAN, "shadow", datetime.now(UTC))
    for _ in range(len(PLANTED) + 2):
        await bp.turn(hub.db, hub.app.state)
    got = await passes(hub)
    assert {r: (p["kind"], p["level"]) for r, p in got.items()} == {
        r: want for r, _, want in PLANTED
    }
    assert got["Log in on the MacBook"]["read_by"] == "words"
    assert not [p for p in got.values() if p["attempt_task"]]  # shadow: nothing is tried


async def test_in_mode_on_one_attempt_is_made_and_ended(hub, repo):  # noqa: F811
    reasons = [r for r, _, _ in PLANTED[5:8]]
    t, cards = await plant(hub, repo, reasons)
    now = datetime.now(UTC)
    await bp.set_mode(hub.db, AYMAN, "on", now)
    for _ in range(5):
        await bp.turn(hub.db, hub.app.state)
    got = await passes(hub)
    assert [p["state"] for p in got.values()] == ["trying"] * 3
    done, failed, late = (got[r] for r in reasons)
    for attempt, to in ((done, "completed"), (failed, "failed")):
        async with hub.db.write() as c:
            await c.execute(
                "UPDATE tasks SET state=? WHERE message_id=?", (to, attempt["attempt_task"])
            )
    await bp.settle(hub.db, hub.app.state, now)
    await bp.settle(hub.db, hub.app.state, now + timedelta(hours=3))
    got = await passes(hub)
    assert [got[r]["state"] for r in reasons] == ["solved", "tried", "tried"]
    assert await stage_of(t, cards[reasons[0]]) == "in_progress"  # the wait ended by itself
    assert await stage_of(t, cards[reasons[1]]) == "blocked"
    assert (
        "could not do it" in got[reasons[1]]["tried_note"]
        and "in time" in got[reasons[2]]["tried_note"]
    )


async def test_off_writes_nothing_and_on_turns_the_blocked_clock_on(hub, repo):  # noqa: F811
    await plant(hub, repo, [PLANTED[0][0]])
    now = datetime.now(UTC)
    await bp.set_mode(hub.db, AYMAN, "off", now)
    await bp.turn(hub.db, hub.app.state)
    assert not await passes(hub)
    assert await blocked_clock.mode(hub.db) == "shadow"
    await bp.set_mode(hub.db, AYMAN, "on", now)
    assert await blocked_clock.mode(hub.db) == "on"


async def test_a_wait_nobody_confirmed_for_two_days_becomes_whenever(hub, repo):  # noqa: F811
    await plant(hub, repo, [PLANTED[0][0]])
    now = datetime.now(UTC)
    await bp.turn(hub.db, hub.app.state)
    b = (await passes(hub))[PLANTED[0][0]]["blocker_id"]
    later = now + timedelta(days=3)
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO hub_state(key, value, updated_at) VALUES ('blocked-clock:on:kg2-lead-1', ?, 't')",
            (f'{{"at": "x", "told": {{"{b}": "{bp._iso(now + timedelta(minutes=1))}"}}}}',),
        )
    await bp.unconfirmed(hub.db, now + timedelta(days=1))
    assert (await passes(hub))[PLANTED[0][0]]["level"] == "today"
    await bp.unconfirmed(hub.db, later)
    assert (await passes(hub))[PLANTED[0][0]]["level"] == "whenever"


async def test_a_note_that_says_waiting_gets_one_question(hub, repo):  # noqa: F811
    t = await setup(hub, repo)
    k = await card(hub, t, "Quiet", "in_progress")
    assert (
        await move(t, "e1", k, "in_progress", note="waiting for Ayman to approve it")
    ).status_code == 200
    now = datetime.now(UTC)
    assert await bp.says_waiting(hub.db, hub.app.state, now) == [k]
    assert await bp.says_waiting(hub.db, hub.app.state, now + timedelta(minutes=5)) == []
    assert len(await told(hub, E1, "blocker_unblocked_wait")) == 1


@pytest.mark.guard
async def test_home_groups_what_waits_and_not_needed_ends_it(hub, repo, monkeypatch):  # noqa: F811
    hub.app.state.settings.board = "shadow"
    t, cards = await plant(hub, repo, [PLANTED[0][0], PLANTED[4][0], PLANTED[5][0]])
    c = await login(hub)
    before = (await c.get("/dashboard/home-next/body")).text
    assert (
        "When you have time" not in before and 'data-qa="ny-group"' not in before
    )  # shadow or nothing: as before
    said = await c.post("/dashboard/setup/blockers", data={"mode": "on"}, headers=HX)
    assert said.status_code == 200 and await bp.mode(hub.db) == "on"
    for _ in range(3):
        await bp.turn(hub.db, hub.app.state)
    page = (await c.get("/dashboard/home-next/body")).text
    assert ">Sign-ins</h3>" in page and "When you have time (1)" in page
    assert "Being tried first: 1" in page and PLANTED[5][0][:40] not in page
    assert PLANTED[0][0] in (await c.get("/dashboard/setup")).text
    row = next(
        r
        for r in await needs_card.task_rows(hub.db, "ayman", datetime.now(UTC))
        if r["task_id"] == cards[PLANTED[0][0]]
    )
    key = str(c.cookies.get(COOKIE, ""))
    await needs_card.act(hub.db, hub.app.state, AYMAN, row["task_id"], "not_needed", {"seen": needs_card.stamp(key, row["seen"])}, datetime.now(UTC), key)  # fmt: skip
    assert await stage_of(t, cards[PLANTED[0][0]]) == "in_progress"


async def test_an_attempt_whose_wait_cannot_be_ended_comes_back_to_him(hub, repo, monkeypatch):  # noqa: F811
    reason = PLANTED[5][0]
    await plant(hub, repo, [reason])
    now = datetime.now(UTC)
    await bp.set_mode(hub.db, AYMAN, "on", now)
    await bp.turn(hub.db, hub.app.state)
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE tasks SET state='completed' WHERE message_id=?",
            ((await passes(hub))[reason]["attempt_task"],),
        )

    async def refused(*_a, **_k):
        raise HubError(409, "no")

    monkeypatch.setattr(pipeline, "unblock_task", refused)
    await bp.settle(hub.db, hub.app.state, now)
    assert (await passes(hub))[reason]["state"] == "trying"
    await bp.settle(hub.db, hub.app.state, now + timedelta(hours=3))
    assert (await passes(hub))[reason]["state"] == "tried"


def test_what_is_due_now_never_waits_under_when_you_have_time():
    idle = {"id": "a", "passed": {"level": "whenever"}}
    due = {"id": "b", "passed": {"level": "whenever"}, "due": {"now": True}}
    groups, later = bp.sections([idle, due])
    assert later == [idle] and [r for g in groups for r in g["rows"]] == [due]
