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


# ------------------------------------------------------------------------------------------------ item 19: none missed
STOPPED = {
    "Stopped here, the build server refuses my key": True,
    "Nothing more I can do: the download link is dead": True,
    "The page does not load on this machine, so the check did not happen": True,
    "Finished the first half, starting on the second": False,
    "All tests pass, writing the note now": False,
}


async def test_a_note_that_says_stopped_in_other_words_is_asked_about(hub, repo):  # noqa: F811
    t = await setup(hub, repo)
    cards = {}
    for said in STOPPED:
        cards[said] = await card(hub, t, said[:40], "in_progress")
        await t.call("e1", "PUT", f"/v1/tasks/{cards[said]}/stage", json={"stage": "in_progress", "note": said})  # fmt: skip
    read = []

    class Reader:
        async def ask(self, case):
            return []

        async def stopped(self, note):
            read.append(note)
            return STOPPED[note]

    hub.app.state.blocker_haiku = Reader()
    await bp.set_mode(hub.db, AYMAN, "on", datetime.now(UTC))
    for _ in range(len(STOPPED) + 3):
        await bp.turn(hub.db, hub.app.state)
    asked = " ".join(await told(hub, E1, "blocker_unblocked_wait"))
    assert {said for said, k in cards.items() if k in asked} == {s for s, v in STOPPED.items() if v}
    assert sorted(read) == sorted(STOPPED)  # each note is read once


def seeing(seen: list, who: str | None = "") -> object:
    class Sees:
        async def ask(self, case):
            seen.append({k for k, _, _ in case.who})
            return [{"kind": "an_agent_can", "level": "today", "minutes": 3, "his": False, "sure": True, "who": who,
                     "try_what": "look at it"}]  # fmt: skip

    return Sees()


async def test_the_second_try_goes_outside_the_blocked_team_when_there_is_somebody(hub, repo):  # noqa: F811
    from tests.teams.conftest import make_team

    await plant(hub, repo, [PLANTED[5][0]])
    other = await make_team(hub, "abc", "Other team")
    async with hub.db.write() as c:
        await c.execute("UPDATE teams SET status='running' WHERE id=?", ("abc",))
    seen: list = []
    hub.app.state.blocker_haiku = seeing(seen, "team:abc")
    await bp.set_mode(hub.db, AYMAN, "on", datetime.now(UTC))
    await bp.turn(hub.db, hub.app.state)
    assert other and "team:abc" in seen[0] and "team:kg2" not in seen[0]
    assert (await passes(hub))[PLANTED[5][0]]["state"] == "trying"


async def waits_on_another(hub, repo) -> tuple:  # noqa: F811
    """A card of kg2 that waits for the lead of another team, with somebody third who could try it."""
    from tests.teams.conftest import make_team

    t = await setup(hub, repo)
    await make_team(hub, "abc", "Other team")
    await hub.make("helper", scopes=["hub:read", "hub:send", "hub:tasks"])
    lead = (await hub.db.fetchone("SELECT lead_agent_id AS a FROM teams WHERE id='abc'"))["a"]
    k = await card(hub, t, "Needs their figures", "in_progress")
    r = await t.call("e1", "POST", f"/v1/tasks/{k}/block", json={"on_kind": "agent", "on_id": lead, "reason": "the figures"})  # fmt: skip
    assert r.status_code == 200, r.text
    seen: list = []
    hub.app.state.blocker_haiku = seeing(seen, "agent:helper")
    await bp.set_mode(hub.db, AYMAN, "on", datetime.now(UTC))
    return t, k, lead, seen


@pytest.mark.parametrize("ends", ["completed", "failed"])
async def test_an_agent_wait_is_tried_then_decided(hub, repo, ends):  # noqa: F811
    t, k, lead, seen = await waits_on_another(hub, repo)
    await bp.turn(hub.db, hub.app.state)
    assert not seen  # the one waited for has its two hours first
    later = datetime.now(UTC) + timedelta(hours=3)
    for _ in range(3):
        await bp.turn(hub.db, hub.app.state, later)
    assert len(seen) == 1 and f"agent:{lead}" not in seen[0]
    attempt = await hub.db.fetchone("SELECT attempt_task AS a FROM blocker_passes")
    async with hub.db.write() as c:
        await c.execute("UPDATE tasks SET state=? WHERE message_id=?", (ends, attempt["a"]))
    for _ in range(2):
        await bp.turn(hub.db, hub.app.state, later)
    mine = (await hub.db.fetchone("SELECT lead_agent_id AS a FROM teams WHERE id='kg2'"))["a"]
    said = await told(hub, mine, "blocker_tried_first")
    if ends == "completed":
        assert await stage_of(t, k) == "in_progress" and not said
    else:
        assert await stage_of(t, k) == "blocked"
        assert len(said) == 1 and "could not do it" in said[0] and k in said[0]


async def nobody_to_try(hub, who=None) -> None:  # noqa: F811
    hub.app.state.blocker_haiku = seeing([], who)
    for m in range(4):  # once, however often it is looked at
        await bp.turn(hub.db, hub.app.state, datetime.now(UTC) + timedelta(hours=3, minutes=m))


@pytest.mark.parametrize("mode", ["on", "shadow"])
async def test_a_wait_nobody_could_try_is_told_to_the_cards_lead_once(hub, repo, mode):  # noqa: F811
    _, k, _, _ = await waits_on_another(hub, repo)
    await bp.set_mode(hub.db, AYMAN, mode, datetime.now(UTC))
    await nobody_to_try(hub)
    said = await told(hub, await lead_of(hub, "kg2"), "blocker_tried_first")
    assert len(said) == (mode == "on")  # shadow changes nothing for anybody
    assert all(k in s and "nobody was found who could try it" in s for s in said)


async def test_a_try_that_is_refused_is_told_to_the_cards_lead_once(hub, repo, monkeypatch):  # noqa: F811
    from hub.teams import project_tasks

    await waits_on_another(hub, repo)

    async def refuses(*a, **k):
        raise HubError(409, "it takes no cards")

    monkeypatch.setattr(project_tasks, "add_project_task", refuses)
    await nobody_to_try(hub, "agent:helper")
    said = await told(hub, await lead_of(hub, "kg2"), "blocker_tried_first")
    assert len(said) == 1 and "cannot take a card" in said[0]


async def test_a_lead_who_is_waited_for_hears_it_and_ayman_does_not(hub, repo):  # noqa: F811
    t = await setup(hub, repo)
    mine = await lead_of(hub, "kg2")
    await agent_wait(hub, t, mine, "Which of the two")
    await bp.set_mode(hub.db, AYMAN, "on", datetime.now(UTC))
    await nobody_to_try(hub)
    assert len(await told(hub, mine, "blocker_tried_first")) == 1
    assert not await hub.db.fetchone("SELECT 1 FROM messages WHERE body LIKE 'Still blocked on%'")


# ------------------------------------------------------------------------------------------------ Haiku does not answer
class Away:
    def __init__(self) -> None:
        self.reads = self.sorts = 0
        self.back = False

    async def ask(self, case):
        self.sorts += 1
        if not self.back:
            raise bp.SorterDown("timeout")
        return [{"kind": "an_agent_can", "level": "today", "minutes": 3, "his": False, "sure": True, "who": "agent:helper",
                 "try_what": "look"}]  # fmt: skip

    async def stopped(self, note):
        self.reads += 1
        if not self.back:
            raise bp.SorterDown("timeout")
        return False


async def test_notes_are_not_read_again_every_minute_while_haiku_is_away(hub, repo):  # noqa: F811
    t = await setup(hub, repo)
    for i in range(6):
        k = await card(hub, t, f"Card {i}", "in_progress")
        await t.call("e1", "PUT", f"/v1/tasks/{k}/stage", json={"stage": "in_progress", "note": f"step {i} in hand"})  # fmt: skip
    hub.app.state.blocker_haiku = away = Away()
    now = datetime.now(UTC)
    await bp.set_mode(hub.db, AYMAN, "on", now)

    async def at(minutes: int) -> int:
        await bp.turn(hub.db, hub.app.state, now + timedelta(minutes=minutes))
        return away.reads

    assert [await at(m) for m in (0, 1, 2, 4)] == [1, 1, 1, 1]
    assert [await at(m) for m in (6, 10, 20)] == [2, 2, 2]  # 5 minutes, then 15
    assert [await at(m) for m in (22, 50, 83)] == [3, 3, 4]  # then 60
    away.back = True
    assert [await at(m) for m in (145, 146)] == [5, 6]  # it answers: one a minute again


async def agent_wait(hub, t, lead: str, title: str) -> str:  # noqa: F811
    k = await card(hub, t, title, "in_progress")
    r = await t.call("e1", "POST", f"/v1/tasks/{k}/block", json={"on_kind": "agent", "on_id": lead, "reason": title})  # fmt: skip
    assert r.status_code == 200, r.text
    return k


async def every_minute(hub, later, minutes) -> None:  # noqa: F811
    for m in minutes:
        await bp.turn(hub.db, hub.app.state, later + timedelta(minutes=m))


async def lead_of(hub, team: str) -> str:  # noqa: F811
    return (await hub.db.fetchone("SELECT lead_agent_id AS a FROM teams WHERE id=?", (team,)))["a"]


async def test_one_failure_then_answers_is_tried_and_nobody_is_told(hub, repo):  # noqa: F811
    t, k, lead, _ = await waits_on_another(hub, repo)
    hub.app.state.blocker_haiku = away = Away()
    later = datetime.now(UTC) + timedelta(hours=3)
    await every_minute(hub, later, [0])
    away.back = True
    await every_minute(hub, later, range(1, 5))
    assert away.sorts == 1 and not await passes(hub)
    await every_minute(hub, later, range(5, 12))
    assert away.sorts == 2 and (await passes(hub))["the figures"]["state"] == "trying"
    assert not await told(hub, await lead_of(hub, "kg2"), "blocker_tried_first")


async def test_a_busy_sorter_costs_the_wait_nothing(hub, repo, monkeypatch):  # noqa: F811
    t, k, lead, _ = await waits_on_another(hub, repo)

    async def busy(state):
        return None

    with monkeypatch.context() as m:
        m.setattr(bp, "_haiku", busy)
        later = datetime.now(UTC) + timedelta(hours=3)
        await every_minute(hub, later, range(3))
    assert not await passes(hub)
    assert not await hub.db.fetchone("SELECT 1 FROM hub_state WHERE key LIKE 'blocker-unread:%'")
    hub.app.state.blocker_haiku = away = Away()
    away.back = True
    await every_minute(hub, later, [3])
    assert (await passes(hub))["the figures"]["state"] == "trying"
    assert not await told(hub, await lead_of(hub, "kg2"), "blocker_tried_first")


async def test_haiku_away_for_an_hour_tells_the_lead_once_and_the_wait_keeps_its_try(hub, repo):  # noqa: F811
    t, k, lead, _ = await waits_on_another(hub, repo)
    hub.app.state.blocker_haiku = away = Away()
    later = datetime.now(UTC) + timedelta(hours=3)
    mine = await lead_of(hub, "kg2")
    await every_minute(hub, later, range(20))
    assert away.sorts == 2 and not await told(hub, mine, "blocker_tried_first")
    await every_minute(hub, later, range(20, 61))
    assert away.sorts == 3 and len(await told(hub, mine, "blocker_tried_first")) == 1
    away.back = True
    await every_minute(hub, later, range(61, 90))
    assert (await passes(hub))["the figures"]["state"] == "trying"
    assert len(await told(hub, mine, "blocker_tried_first")) == 1


async def test_an_unread_wait_does_not_hold_up_older_ones(hub, repo):  # noqa: F811
    t, older, lead, _ = await waits_on_another(hub, repo)
    await agent_wait(hub, t, lead, "Newer wait")
    hub.app.state.blocker_haiku = away = Away()
    later = datetime.now(UTC) + timedelta(hours=3)
    await every_minute(hub, later, [0])
    away.back = True
    await every_minute(hub, later, [5])
    assert set(await passes(hub)) == {"the figures"}
