"""What repeats opens a card (hub/machines/incidents.py, phase 7): three times in a week, one card, at most three a day."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from hub import clockguard
from hub.console import home
from hub.machines import incidents
from tests.teams.conftest import hub, make_team  # noqa: F401  (the fixture)

NOW = datetime(2027, 3, 10, 12, 0, tzinfo=UTC)
DAY = timedelta(days=1)


def line(key: str = "hub:keeper", ago: timedelta = DAY, did: str = "term", what: str = "it has not answered for 3 looks", by: str = "keeper") -> dict:  # fmt: skip
    at = (NOW - ago).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"id": "x", "at": at, "key": key, "what": what, "did": did, "held": None, "by": by}


def job(name: str = "backup", good_ago: timedelta | None = DAY, every_h: int = 26) -> dict:
    ref = None if good_ago is None else (NOW - good_ago).timestamp()
    return {"name": name, "every_s": every_h * 3600, "first": (NOW - 30 * DAY).timestamp(), "good": ref}  # fmt: skip


def keys(lines=(), jobs=(), after=None) -> list[str]:
    return [w.key for w in incidents.wanted(lines, jobs, after or {}, NOW)]


# ------------------------------------------------------------------------------------------------------- the rule


def test_three_times_in_a_week_deserve_a_card_and_two_do_not():
    assert keys([line(), line()]) == []
    assert keys([line(), line(ago=2 * DAY), line(ago=6 * DAY)]) == ["hub:keeper"]
    assert keys([line(), line(), line(ago=8 * DAY)]) == []


def test_practice_and_notes_about_a_step_count_for_nothing():
    said = [line(did="would restart it")] * 5
    notes = [line(what=w, did="term") for w in incidents.FOLLOW_UPS] + [line(did="term did not work")]  # fmt: skip
    assert keys(said + notes) == []


def test_only_what_happened_after_the_last_card_was_closed_counts():
    three = [line(ago=3 * DAY), line(ago=2 * DAY), line(ago=DAY)]
    assert keys(three, after={"hub:keeper": NOW - 2.5 * DAY}) == []
    assert keys(three, after={"hub:keeper": NOW - 4 * DAY}) == ["hub:keeper"]


def test_a_job_three_days_past_its_time_deserves_one():
    # every 26 h, so late after 34 h 40 min, and a card three days after that
    late = timedelta(hours=26 * 4 / 3) + incidents.LATE
    assert keys(jobs=[job(good_ago=late - timedelta(hours=1))]) == []
    assert keys(jobs=[job(good_ago=late + timedelta(hours=1))]) == ["job:backup:overdue"]
    assert keys(jobs=[job(good_ago=None)]) == [
        "job:backup:overdue"
    ]  # never ran well: from when it was first seen
    assert keys(jobs=[job(good_ago=20 * DAY)], after={"job:backup:overdue": NOW - DAY}) == []


def test_the_words_of_a_card_are_fixed_ones():
    secret = "launchctl said: no such thing /Users/somebody"
    got = incidents.wanted([line(what=secret, did="gave up")] * 3, [], {}, NOW)
    assert got[0].title == "Comes back: hub had to be repaired"
    assert "the keeper gave up repairing it" in got[0].body and secret not in got[0].body
    assert all(len(incidents.title_of(k)) <= 60 for k in (f"job:{'x' * 80}:overdue", f"{'y' * 80}:left-over"))  # fmt: skip


# ------------------------------------------------------------------------------------------------------- the hub


@pytest.fixture
async def world(hub, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("AGENT_INFRA_DATA", str(tmp_path / "data"))
    await make_team(hub, "agent-hub", "Agent Hub")
    (tmp_path / "data" / "run" / "jobs").mkdir(parents=True)
    state = hub.app.state

    class World:
        db = hub.db
        settings = state.settings

        def happened(self, *lines: dict) -> None:
            with (tmp_path / "data" / "run" / "incidents.jsonl").open("a") as f:
                f.writelines(json.dumps(x) + "\n" for x in lines)

        def switch(self, value: str) -> None:
            monkeypatch.setattr(state.settings, "incident_cards", value)

        async def look(self, later: timedelta = timedelta(0)) -> None:
            await incidents.look(hub.db, state, NOW + later)

        async def cards(self) -> list[tuple[str, str, str]]:
            rows = await hub.db.fetchall(
                "SELECT title, assignee_id, message_id FROM tasks WHERE title LIKE 'Comes back:%' ORDER BY rowid"
            )
            return [(r["title"], r["assignee_id"], r["message_id"]) for r in rows]

        async def panel(self) -> list[str]:
            got = await home.system_panel(hub.db, state, [])
            return [r["text"] for g in got["groups"] if g["title"] == "What repeats" for r in g["rows"]]  # fmt: skip

    return World()


async def test_in_practice_it_only_says_what_it_would_open(world):
    world.happened(line(), line(), line())
    await world.look()
    await world.look()
    assert await world.cards() == []
    assert await world.panel() == ["Comes back: hub had to be repaired"]
    await world.look(8 * DAY)  # a week without it: taken off the page
    assert await world.panel() == []


async def test_switched_on_what_it_would_have_opened_is_opened_once_for_the_lead(world):
    world.happened(line(), line(), line())
    await world.look()
    world.switch("on")
    await world.look()
    await world.look()
    ((title, assignee, _),) = await world.cards()
    assert (title, assignee) == ("Comes back: hub had to be repaired", "agent-hub-lead-1")
    assert await world.panel() == []


async def test_a_closed_card_and_it_comes_back_gives_a_new_one_that_names_it(world):
    world.switch("on")
    world.happened(line(), line(), line())
    await world.look()
    ((_, _, first),) = await world.cards()
    async with world.db.write() as c:
        await c.execute("UPDATE tasks SET state='completed' WHERE message_id=?", (first,))
    await world.look()
    assert len(await world.cards()) == 1  # the three lines are the closed card's
    again = -timedelta(hours=1)
    world.happened(line(ago=again), line(ago=again), line(ago=again))
    await world.look(timedelta(hours=2))
    cards = await world.cards()
    assert len(cards) == 2
    body = await world.db.fetchone("SELECT body FROM messages WHERE id=?", (cards[1][2],))
    assert f"The card before this one: {first}" in body["body"]


async def test_fifty_faults_make_three_cards_and_one_that_lists_the_rest(world):
    world.switch("on")
    world.happened(*[line(f"s{n:02}:keeper") for n in range(50) for _ in range(3)])
    await world.look()
    await world.look()
    titles = [t for t, _, _ in await world.cards()]
    assert len(titles) == 4 and titles[-1] == "Comes back: more than a day's cards"
    await world.look(
        DAY
    )  # the next day: three more of their own, the collecting card stays the one
    titles = [t for t, _, _ in await world.cards()]
    assert len(titles) == 7 and titles.count("Comes back: more than a day's cards") == 1


async def test_a_jumped_clock_opens_nothing(world, monkeypatch):
    async def holds() -> bool:
        return True

    monkeypatch.setattr(clockguard, "holds", holds)
    world.switch("on")
    world.happened(line(), line(), line())
    await world.look()
    assert await world.cards() == []


async def test_no_such_team_says_it_and_tries_again(world, monkeypatch):
    world.switch("on")
    monkeypatch.setattr(incidents, "TEAM", "nobody")
    world.happened(line(), line(), line())
    await world.look()
    assert await world.db.fetchall("SELECT 1 FROM incident_cards") == []


# ------------------------------------------------------------------------------------------------- the self-test


def post(ago: int, body: str) -> tuple[str, str]:
    at = NOW - ago * DAY
    return at.strftime("%Y-%m-%dT%H:%M:%S.000Z"), f"selftest {at:%Y-%m-%d %H:%M} UTC: {body}"


RED = "FAIL (1/2) dod-check PASS · stale-code FAIL"
GREEN = "PASS (2/2) dod-check PASS · stale-code PASS"


def red(*posts: tuple[str, str]) -> list[str]:
    return sorted(incidents.red_nights(posts, NOW))


def test_red_three_nights_running_is_a_card_and_two_are_not():
    assert red(post(2, RED), post(1, RED), post(0, RED)) == ["stale-code"]
    assert red(post(1, RED), post(0, RED)) == []
    assert red(post(3, RED), post(1, RED), post(0, RED)) == [
        "stale-code"
    ]  # a night the Mac was off
    assert red(post(9, RED), post(1, RED), post(0, RED)) == []  # that is not running
    assert (
        red(post(5, RED), post(4, RED), post(3, RED)) == []
    )  # nothing newer: the job is what is wrong
    assert red(post(2, RED), post(1, GREEN), post(0, RED)) == []


def test_the_last_word_of_a_day_counts_and_a_run_slept_through_says_nothing():
    assert red(post(2, RED), post(1, RED), post(0, RED), post(0, GREEN)) == []
    assert red(post(2, RED), post(1, RED), post(0, f"{RED} · ran during sleep")) == []


async def test_a_parked_line_gets_no_card_until_its_day_ends(world):
    world.switch("on")
    async with world.db.write() as c:
        await c.execute(
            "INSERT OR IGNORE INTO agents(id, kind, lifecycle, trust_tier, created_at)"
            " VALUES ('selftest','sdk_worker','permanent','local','2027-01-01T00:00:00.000Z')"
        )
        for ago in (2, 1, 0):
            at, body = post(ago, "FAIL (0/1) redteam-due FAIL")
            await c.execute(
                "INSERT INTO messages(id, room_id, sender_id, body, created_at) VALUES (?,'room-ops','selftest',?,?)",
                (f"st{ago}", body, at),
            )
    assert "redteam-due" in await incidents.parked(
        world.db, NOW
    )  # parked from the start (migration 088)
    await world.look()
    assert await world.cards() == []
    async with world.db.write() as c:
        await c.execute(
            """UPDATE hub_state SET value='{"until": "2027-03-01"}' WHERE key='parked:redteam-due'"""
        )
    await world.look()
    assert [t for t, _, _ in await world.cards()] == [
        "Comes back: the self-test line redteam-due is red"
    ]


async def test_a_lead_that_is_not_an_agent_yet_leaves_the_card_unassigned(world):
    async with world.db.write() as c:
        await c.execute("UPDATE teams SET lead_agent_id='nobody-yet' WHERE id='agent-hub'")
    world.switch("on")
    world.happened(line(), line(), line())
    await world.look()
    ((_, assignee, _),) = await world.cards()
    assert assignee is None


async def test_a_card_that_fails_half_way_is_tried_once_a_day(world, monkeypatch):
    from hub.teams import pipeline

    tried = []

    async def fails(*a, **k):
        tried.append(1)
        raise RuntimeError("half way")

    monkeypatch.setattr(pipeline, "add_task", fails)
    world.switch("on")
    world.happened(line(), line(), line())
    await world.look()
    await world.look(timedelta(minutes=5))
    assert len(tried) == 1
    await world.look(timedelta(days=1, minutes=1))
    assert len(tried) == 2


async def test_an_odd_line_or_note_is_passed_over_and_the_rest_still_counts(world, tmp_path):
    run = tmp_path / "data" / "run"
    odd = [{**line(), "what": ["a", "list"], "by": "job"}, {**line(), "key": 7}, [1, 2], "words", {**line(), "did": None}]  # fmt: skip
    world.happened(*odd, line(), line(), line())
    with (run / "incidents.jsonl").open("a") as f:
        f.write("[" * 100_000 + "\n{half\n")
    good = {"name": "x", "every_s": 3600, "first": 1.0, "good": None}
    for n, bad in enumerate([{**good, "every_s": 1e300}, {**good, "first": float("inf")}, {**good, "good": "soon"}, {**good, "name": 3}, [good]]):  # fmt: skip
        (run / "jobs" / f"odd{n}.json").write_text(json.dumps(bad))
    assert len(incidents.read_lines(run)) == 3 and incidents.read_jobs(run) == []
    await world.look()
    assert await world.panel() == ["Comes back: hub had to be repaired"]


async def test_switched_on_what_lost_its_reason_leaves_the_page(world):
    world.happened(*[line(f"s{n}:keeper") for n in range(5) for _ in range(3)])
    await world.look()
    assert (
        "Comes back: more than a day's cards" in await world.panel()
        and len(await world.panel()) == 4
    )
    world.switch("on")
    await world.look(8 * DAY)  # a week later none of it is still a reason
    assert await world.panel() == [] and await world.cards() == []


async def test_what_practice_listed_today_does_not_use_up_the_days_cards(world):
    world.happened(*[line(f"s{n}:keeper") for n in range(3) for _ in range(3)])
    await world.look()
    assert len(await world.panel()) == 3
    world.switch("on")
    await world.look()
    titles = [t for t, _, _ in await world.cards()]
    assert len(titles) == 3 and "Comes back: more than a day's cards" not in titles
    assert await world.panel() == []


async def test_in_practice_the_list_keeps_to_three_a_day(world):
    world.happened(*[line(f"s{n}:keeper") for n in range(9) for _ in range(3)])
    await world.look()
    await world.look()
    assert len(await world.panel()) == 4  # three, and the one that collects


async def test_a_number_that_got_worse_only_says_so_until_its_own_switch_is_on(
    world, tmp_path, monkeypatch
):
    lines = [
        json.dumps(
            {
                "day": (NOW.astimezone().date() - timedelta(days=ago + 1)).isoformat(),
                "answers_ms": {"ready": 900 if ago < 12 else 100},
            }
        )
        for ago in range(60)
    ]
    (tmp_path / "data" / "measures.jsonl").write_text("\n".join(lines) + "\n")
    world.switch("on")  # cards for what repeats are on; this one has its own switch
    await world.look()
    await world.look()
    assert await world.panel() == ["Got worse: the hub's answer time"]
    made = "SELECT title, assignee_id FROM tasks WHERE title LIKE 'Got worse:%'"
    assert await world.db.fetchall(made) == []
    monkeypatch.setattr(world.settings, "worse_cards", "on")
    await world.look()
    await world.look()
    assert [tuple(r) for r in await world.db.fetchall(made)] == [
        ("Got worse: the hub's answer time", "agent-hub-lead-1")
    ]


async def test_what_only_would_open_never_makes_the_card_for_what_did_not_fit(world, tmp_path):
    lines = [
        json.dumps(
            {
                "day": (NOW.astimezone().date() - timedelta(days=ago + 1)).isoformat(),
                "answers_ms": {"ready": 900 if ago < 12 else 100},
            }
        )
        for ago in range(60)
    ]
    (tmp_path / "data" / "measures.jsonl").write_text("\n".join(lines) + "\n")
    world.switch("on")  # the got-worse switch stays off
    for name in ("hub", "brain-mcp", "brain-indexer"):  # three real ones: the day is full
        world.happened(*(line(f"{name}:keeper") for _ in range(3)))
    await world.look()
    await world.look()
    assert len(await world.cards()) == 3
    assert await world.db.fetchall("SELECT 1 FROM tasks WHERE title LIKE '%more than a day%'") == []
    assert await world.panel() == ["Got worse: the hub's answer time"]
