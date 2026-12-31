from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import timedelta

import pytest

from hub.auth.deps import AuthContext
from hub.config import Settings
from hub.rooms.errors import HubError
from hub.sorter import check, service
from hub.sorter.ports import ProjectChoice
from tests.at_once import at_once
from tests.sorter.conftest import ACCOUNT, MIN, Category, House, answer, local

H = timedelta(hours=1)
HIM = AuthContext("ayman", "human", "owner", "permanent", None, frozenset(), "t")
AGENT = AuthContext("alpha", "claude_code", "local", "permanent", None, frozenset(), "t")


async def test_a_task_is_recorded_landed_and_marked_done(house: House):
    await house.arrive("m1")
    await house.turn(6 * MIN)
    [r] = await house.results()
    assert (r["verdict"], r["domain_id"], r["project_id"], r["new_project"], r["landed"]) == (
        "task",
        "yuen",
        "new-1",
        "Client question",
        1,
    )
    assert r["outside_ids"] == '["m1"]'
    assert r["sender"] == "Dana <dana@bluekite.example>"
    assert [x["verdict"] for x in await house.landed()] == ["task"]
    assert await house.queued() == {"m1": "done"}
    [b] = await house.batches()
    assert (b["state"], b["result_code"], b["results"], b["account"]) == (
        "done",
        "ok",
        1,
        "claude-sorting",
    )
    assert house.sorter.accounts == [ACCOUNT]


async def test_the_trial_records_and_makes_nothing(house: House):
    await house.state("sorter_mode", "shadow")
    await house.arrive("m1")
    await house.turn(6 * MIN)
    [r] = await house.results()
    assert (r["verdict"], r["landed"], r["project_id"]) == ("task", 0, None)
    assert await house.landed() == []
    assert await house.queued() == {"m1": "done"}


async def test_off_takes_nothing_and_writes_nothing(house: House):
    await house.arrive("m1")
    await house.state("sorter_mode", "off")
    before = house.db.conn.total_changes
    await house.turn(6 * MIN)
    await house.turn(5 * H)
    assert house.db.conn.total_changes == before
    assert house.sorter.batches == [] and house.sources.fetched == []


@pytest.mark.parametrize("chosen", ["", "/accounts/not-on-the-list"])
async def test_without_a_chosen_account_nothing_is_sorted(house: House, chosen: str):
    await house.state(service.ACCOUNT_KEY, chosen)
    await house.arrive("m1")
    await house.turn(6 * MIN)
    assert house.sorter.batches == [] and await house.queued() == {"m1": "waiting"}


async def test_not_started_while_memory_is_tight(house: House):
    await house.arrive("m1")
    house.busy = True
    await house.turn(6 * MIN)
    assert house.sorter.batches == [] and await house.batches() == []
    house.busy = False
    await house.turn()
    assert await house.queued() == {"m1": "done"}


async def test_a_chat_waits_until_it_is_quiet_but_not_for_ever(house: House):
    await house.source("chat", "imessage")
    start = house.now
    for n in range(12):
        await house.arrive(f"c{n}", "group", source="chat")
        await house.turn(3 * MIN)
        if house.sorter.batches:
            break
    assert house.now - start == 30 * MIN
    assert len(house.sorter.seen()[0]) == 10  # the whole stretch, in one go


async def test_the_quiet_time_is_a_setting(house: House):
    await house.state(service.QUIET_KEY, "1")
    await house.arrive("m1")
    await house.turn(MIN)
    assert await house.queued() == {"m1": "done"}


def several(house: House) -> None:
    house.sorting.cfg = replace(house.sorting.cfg, conversations=8)


async def test_a_session_gets_one_conversation_and_a_turn_takes_all_that_is_ready(house: House):
    for n in range(12):
        await house.arrive(f"m{n:02}")
    await house.turn(6 * MIN)
    assert [len(s) for s in house.sorter.seen()] == [1] * 12
    assert set((await house.queued()).values()) == {"done"}


async def test_after_a_failure_the_next_session_waits_for_the_next_turn(house: House):
    for n in range(3):
        await house.arrive(f"m{n}")
    house.sorter.down = ["limit"]
    await house.turn(6 * MIN)
    assert len(house.sorter.batches) == 1


async def test_a_batch_is_a_few_conversations(house: House):
    several(house)
    for n in range(12):
        await house.arrive(f"m{n:02}")
    await house.turn(6 * MIN)
    assert [len(s) for s in house.sorter.seen()] == [8, 4]
    assert [b["conversations"] for b in await house.batches()] == [8, 4]
    assert set((await house.queued()).values()) == {"done"}
    assert len(await house.results()) == 12


async def test_a_deleted_message_is_dropped(house: House):
    await house.arrive("m1")
    await house.arrive("m2")
    del house.sources.texts["mail", "m1"]
    await house.turn(6 * MIN)
    assert await house.queued() == {"m1": "dropped", "m2": "done"}
    assert [r["outside_ids"] for r in await house.results()] == ['["m2"]']


async def test_when_all_are_deleted_no_session_runs(house: House):
    await house.arrive("m1")
    house.sources.texts.clear()
    await house.turn(6 * MIN)
    assert house.sorter.batches == [] and await house.queued() == {"m1": "dropped"}
    assert [b["state"] for b in await house.batches()] == ["done"]


async def test_a_source_that_fails_waits_and_the_others_are_sorted(house: House):
    await house.source("drive", "drive")
    await house.arrive("m1")
    await house.arrive("d1", source="drive")
    house.sources.broken["drive"] = "signed_out"
    await house.turn(6 * MIN)
    assert await house.queued() == {"m1": "done", "d1": "waiting"}
    [row] = await house.rows("SELECT * FROM sort_queue WHERE outside_id='d1'")
    assert row["attempts"] == 0 and row["not_before"]
    house.sources.broken.clear()
    await house.turn(6 * MIN)
    assert (await house.queued())["d1"] == "done"


async def test_a_source_that_is_disconnected_during_the_session_keeps_nothing(house: House):
    def say(batch):
        return [answer(c.key) for c in batch.conversations]

    async def off() -> None:
        async with house.db.write() as c:
            await c.execute("UPDATE sources SET state='off'")

    real = house.sorter.sort

    async def sort(batch):
        await off()
        return await real(batch)

    house.sorter.say, house.sorter.sort = say, sort  # type: ignore[method-assign]
    await house.arrive("m1")
    await house.turn(6 * MIN)
    assert await house.results() == [] and await house.landed() == []
    assert await house.queued() == {"m1": "waiting"}


async def test_switched_off_during_the_session_nothing_is_made(house: House):
    real = house.sorter.sort

    async def sort(batch):
        await house.state("sorter_mode", "off")
        return await real(batch)

    house.sorter.sort = sort  # type: ignore[method-assign]
    await house.arrive("m1")
    await house.turn(6 * MIN)
    assert await house.results() == [] and await house.queued() == {"m1": "waiting"}


@pytest.mark.parametrize("kind", ["limit", "offline", "signed_out"])
async def test_a_session_that_cannot_be_had_costs_the_messages_nothing(house: House, kind: str):
    house.sorter.always = kind
    await house.arrive("m1")
    waits = []
    await house.turn(6 * MIN)
    for _ in range(8):
        [b] = (await house.batches())[-1:]
        assert b["result_code"] == kind
        since, n = house.now, len(house.sorter.batches)
        while len(house.sorter.batches) == n:
            await house.turn(MIN)
        waits.append(house.now - since)
    assert waits == sorted(waits) and waits[-1] == 30 * MIN
    [row] = await house.rows("SELECT * FROM sort_queue")
    assert (row["state"], row["attempts"]) == ("waiting", 0)
    house.sorter.always = None
    await house.turn(30 * MIN)
    assert await house.queued() == {"m1": "done"}
    assert await house.rows("SELECT * FROM hub_state WHERE key=?", service.DOWN_KEY) == []


async def test_another_account_does_not_wait_for_the_first_ones_pause(house: House):
    house.sorter.down = ["signed_out"]
    await house.arrive("m1")
    await house.turn(6 * MIN)
    house.sorting.cfg = service.Config(mode="on", accounts=(ACCOUNT, "/accounts/two"))
    await house.state(service.ACCOUNT_KEY, "/accounts/two")
    await house.turn(MIN)
    assert await house.queued() == {"m1": "done"}


@pytest.mark.parametrize("bad", [0, 3, 7])
async def test_the_one_bad_conversation_is_found_and_goes_to_him(house: House, bad: int):
    for n in range(8):
        await house.arrive(f"m{n}")
    house.sorter.bad = {f"m{bad}"}
    await house.turn(6 * MIN)
    for _ in range(100):
        await house.turn(31 * MIN)
    assert set((await house.queued()).values()) == {"done"}
    results = {r["outside_ids"]: r for r in await house.results()}
    assert len(results) == 8
    verdicts = {k: r["verdict"] for k, r in results.items()}
    assert verdicts.pop(f'["m{bad}"]') == "unclear" and set(verdicts.values()) == {"task"}
    assert results[f'["m{bad}"]']["summary"] == check.NOT_SORTED
    assert len(await house.landed()) == 8


async def test_a_message_that_times_out_alone_becomes_unclear_after_three(house: House):
    house.sorter.down = ["timeout", "timeout", "timeout"]
    await house.arrive("m1")
    await house.turn(6 * MIN)
    await house.turn(31 * MIN)
    await house.turn(31 * MIN)
    [r] = await house.results()
    assert r["verdict"] == "unclear" and await house.queued() == {"m1": "done"}
    assert house.sorter.seen()[-1] == ["probe"]


async def test_when_every_session_crashes_no_message_is_given_up(house: House):
    house.sorter.always = "crash"
    for n in range(3):
        await house.arrive(f"m{n}")
    await house.turn(6 * MIN)
    for _ in range(60):
        await house.turn(31 * MIN)
    assert await house.results() == []
    assert set((await house.queued()).values()) == {"waiting"}
    house.sorter.always = None
    for _ in range(10):
        await house.turn(31 * MIN)
    assert [r["verdict"] for r in await house.results()] == ["task"] * 3


async def test_land_that_fails_undoes_the_results_too(house: House):
    await house.arrive("m1")
    house.faults.fail = {"after_land"}
    await house.turn(6 * MIN)
    assert await house.results() == [] and await house.landed() == []
    assert await house.queued() == {"m1": "waiting"}
    await house.turn(2 * MIN)
    assert len(await house.results()) == len(await house.landed()) == 1


async def test_two_messages_of_one_new_thing_make_one_project(house: House):
    several(house)
    await house.arrive("m1")
    await house.arrive("m2")
    await house.turn(6 * MIN)
    assert [r["project_id"] for r in await house.results()] == ["new-1", "new-1"]
    assert [s.new_name for s in house.projects.lands] == ["Client question", None]


async def test_a_skip_is_only_listed_and_can_be_brought_back(house: House):
    house.sorter.say = lambda b: [
        answer(c.key, verdict="skip", new_project=None, summary="An advertisement")
        for c in b.conversations
    ]
    await house.arrive("m1")
    await house.turn(6 * MIN)
    assert await house.landed() == [] and await house.queued() == {"m1": "done"}
    [one] = await house.sorting.skipped_today(house.now)
    assert (one.summary, one.source_id) == ("An advertisement", "mail")
    assert await house.sorting.skipped_today(house.now + 24 * H) == []
    with pytest.raises(HubError):
        await house.sorting.bring_back(AGENT, one.id, house.now)
    await house.sorting.bring_back(HIM, one.id, house.now)
    [r] = await house.results()
    assert (r["verdict"], r["sure"], r["landed"]) == ("unclear", 0, 1)
    assert [x["verdict"] for x in await house.landed()] == ["unclear"]
    assert await house.sorting.skipped_today(house.now) == []
    with pytest.raises(HubError):
        await house.sorting.bring_back(HIM, one.id, house.now)  # not twice
    assert len(await house.landed()) == 1


async def test_skipped_today_begins_at_his_midnight(house: House):
    house.sorter.say = lambda b: [answer(c.key, verdict="skip") for c in b.conversations]
    house.now = local(23, 40)
    await house.arrive("late")
    await house.turn(6 * MIN)
    assert len(await house.sorting.skipped_today(local(23, 59))) == 1
    assert await house.sorting.skipped_today(local(0, 1, day=11)) == []


async def test_his_correction_is_shown_to_the_next_session(house: House):
    await house.source("other", "drive")
    await house.arrive("m1")
    await house.turn(6 * MIN)
    [r] = await house.results()
    for bad in (
        {},
        {"domain_id": "nowhere"},
        {"project_id": "nothing"},
        {"owner": ("agent", "stranger")},
    ):
        with pytest.raises(HubError):
            await house.sorting.learn(HIM, r["id"], house.now, **bad)  # type: ignore[arg-type]
    with pytest.raises(HubError):
        await house.sorting.learn(AGENT, r["id"], house.now, domain_id="school")
    with pytest.raises(HubError):
        await house.sorting.learn(HIM, "01NOTHERE", house.now, domain_id="school")
    await house.sorting.learn(HIM, r["id"], house.now, domain_id="school", owner=("agent", "alpha"))
    assert (await house.results())[0]["mark"] == "wrong"
    await house.arrive("m2", "t-m1")
    await house.turn(6 * MIN)
    batch = house.sorter.batches[-1]
    assert batch.corrections == (
        {"about": "A client asks something", "domain_id": "school", "project_id": None},
    )
    [conv] = batch.conversations
    assert [b["summary"] for b in conv.before] == ["A client asks something"]


async def test_corrections_of_the_same_source_come_first_and_are_limited(house: House):
    async with house.db.write() as c:
        for n, source in enumerate(["mail", "other", "mail", "other"]):
            await c.execute(
                "INSERT INTO sort_examples(id, result_id, source_id, about, at, active) VALUES (?,?,?,?,?,1)",
                (f"e{n}", "r", source, f"about {n}", f"2027-02-0{n + 1}T00:00:00.000Z"),
            )
    await house.state(service.EXAMPLES_KEY, "3")
    await house.arrive("m1")
    await house.turn(6 * MIN)
    assert [x["about"] for x in house.sorter.batches[0].corrections] == [
        "about 2",
        "about 0",
        "about 3",
    ]


async def test_old_results_go_unless_their_project_is_open(house: House):
    house.sorter.say = lambda b: [
        answer(
            c.key,
            project_id="p-grant" if c.messages[0].outside_id == "m1" else None,
            domain_id="work",
        )
        for c in b.conversations
    ]
    await house.arrive("m1")
    await house.arrive("m2")
    await house.turn(6 * MIN)
    await house.state("sorter_mode", "off")  # off: what is stored still expires
    await house.turn(89 * 24 * H)
    assert len(await house.results()) == 2
    await house.turn(2 * 24 * H)
    assert [r["outside_ids"] for r in await house.results()] == ['["m1"]']
    assert await house.batches() == []
    house.projects.every = []
    await house.turn(24 * H)
    assert await house.results() == []


async def test_the_days_are_a_setting(house: House):
    await house.state(service.KEEP_KEY, "1")
    await house.arrive("m1")
    await house.turn(6 * MIN)
    await house.turn(48 * H)
    assert await house.results() == []


async def test_delete_what_was_stored_of_a_source(house: House):
    await house.source("other", "drive")
    await house.arrive("m1")
    await house.arrive("d1", source="other")
    await house.turn(6 * MIN)
    for r in await house.results():
        await house.sorting.learn(HIM, r["id"], house.now, domain_id="school")
    async with house.db.write() as c:
        assert await service.forget_source(c, "mail") == 2
    assert [r["source_id"] for r in await house.results()] == ["other"]
    assert [r["source_id"] for r in await house.rows("SELECT * FROM sort_examples")] == ["other"]


async def test_one_alert_per_outage(house: House):
    house.sorter.always = "signed_out"
    await house.arrive("m1")
    for _ in range(3):
        await house.turn(30 * MIN)
        await house.sender.tick(house.now)
    assert house.told() == []
    for n in range(20):
        await house.turn(30 * MIN)
        await house.arrive(f"more{n}")
        await house.sender.tick(house.now)
    assert len(house.told()) == 1
    assert "waited over 2 hours" in house.told()[0] and "signed out" in house.told()[0]
    house.sorter.always = None
    for _ in range(8):
        await house.turn(31 * MIN)
        await house.sender.tick(house.now)
    assert set((await house.queued()).values()) == {"done"} and len(house.told()) == 1
    house.sorter.always = "offline"  # the next outage is told again
    await house.arrive("x")
    for _ in range(14):  # into the next morning: it is no critical push
        await house.turn(30 * MIN)
        await house.sender.tick(house.now)
    assert len(house.told()) == 2 and "cannot be reached" in house.told()[1]


async def test_no_account_is_told_too_when_messages_pile_up(house: House):
    await house.state(service.ACCOUNT_KEY, "")
    await house.arrive("m1")
    await house.turn(3 * H)
    await house.sender.tick(house.now)
    assert len(house.told()) == 1 and "no Claude account" in house.told()[0]


async def test_two_turns_at_once_run_one_session(house: House):
    await house.arrive("m1")
    house.now += 6 * MIN
    a, b = house.sorting, None
    house.restart()
    b = house.sorting
    out = await at_once(house.db, a.turn(house.now), b.turn(house.now))
    assert out == [None, None]
    assert len(house.sorter.batches) == 1
    assert len(await house.results()) == len(await house.landed()) == 1


async def test_nobody_starts_while_a_batch_has_its_lease(house: House):
    await house.arrive("m1")
    house.faults.die = {"sort"}
    await house.turn(6 * MIN)
    await house.arrive("m2")
    await house.turn(6 * MIN)
    assert len(house.sorter.batches) == 1  # the lease of the dead one still holds
    await house.turn(10 * MIN)
    assert await house.queued() == {"m1": "done", "m2": "done"}
    assert [b["state"] for b in await house.batches()] == ["expired", "done", "done"]


async def test_a_batch_that_comes_back_after_its_lease_writes_nothing(house: House):
    real = house.sorter.sort
    other: list[service.Sorting] = []

    async def slow(batch):
        house.sorter.sort = real  # type: ignore[method-assign]
        out = await real(batch)
        house.restart()
        other.append(house.sorting)
        await house.sorting.turn(house.now + 11 * MIN)  # another takes it over
        return out

    house.sorter.sort = slow  # type: ignore[method-assign]
    first = house.sorting
    await house.arrive("m1")
    house.now += 6 * MIN
    await first.turn(house.now)
    assert len(await house.results()) == len(await house.landed()) == 1


POINTS = ["take", "fetch", "sort", "after_sort", "land", "after_land", "done", "after_done"]


@pytest.mark.parametrize("point", POINTS)
async def test_a_crash_at_any_step_loses_nothing_and_lands_nothing_twice(house: House, point: str):
    await house.arrive("m1")
    await house.arrive("m2")
    house.faults.die = {point}
    await house.turn(6 * MIN)
    assert not house.faults.die, "the point was not reached"
    assert await house.results() == [] and await house.landed() == []
    for _ in range(3):
        await house.turn(11 * MIN)
    assert await house.queued() == {"m1": "done", "m2": "done"}
    assert sorted(r["outside_ids"] for r in await house.results()) == ['["m1"]', '["m2"]']
    assert len(await house.landed()) == 2


@pytest.mark.parametrize(
    "statement",
    ["INSERT INTO sort_batches", "INSERT INTO sort_results", "UPDATE sort_batches SET state"],
)
async def test_a_crash_around_the_sorters_own_rows(house: House, monkeypatch, statement: str):
    await house.arrive("m1")
    real = house.db.conn.execute
    died: list[str] = []

    def execute(sql, *args):
        if statement in sql and not died:
            died.append(sql)
            from tests.sorter.conftest import Crash

            raise Crash
        return real(sql, *args)

    monkeypatch.setattr(house.db.conn, "execute", execute)
    await house.turn(6 * MIN)
    assert died
    monkeypatch.setattr(house.db.conn, "execute", real)
    for _ in range(3):
        await house.turn(11 * MIN)
    assert await house.queued() == {"m1": "done"}
    assert len(await house.results()) == len(await house.landed()) == 1


async def test_a_category_is_never_skipped(house: House):
    house.domains.kinds = [Category("cat1", "Visa", "anything about the visa", "now", ("uscis",))]
    house.sorter.say = lambda b: [
        answer(c.key, verdict="skip", categories=["cat1"]) for c in b.conversations
    ]
    await house.arrive("m1")
    await house.turn(6 * MIN)
    [r] = await house.results()
    assert r["verdict"] == "unclear" and r["categories"] == '["cat1"]'


async def test_a_project_brings_its_domain(house: House):
    house.projects.every = [ProjectChoice("p-grant", "Grant report", "work")]
    house.sorter.say = lambda b: [
        answer(c.key, verdict="context", domain_id=None, project_id="p-grant", new_project=None)
        for c in b.conversations
    ]
    await house.arrive("m1")
    await house.turn(6 * MIN)
    [r] = await house.results()
    assert (r["verdict"], r["domain_id"], r["project_id"]) == ("context", "work", "p-grant")


async def test_the_loop_goes_on_after_a_turn_that_failed(house: House, monkeypatch, caplog):
    turns: list[int] = []

    async def turn(now):
        turns.append(len(turns))
        if len(turns) == 1:
            raise RuntimeError("ZEBRAQUARTZ")
        if len(turns) == 3:
            raise asyncio.CancelledError

    monkeypatch.setattr(house.sorting, "turn", turn)
    monkeypatch.setattr(service, "TICK_S", 0)
    with pytest.raises(asyncio.CancelledError):
        await service.loop(house.sorting)
    assert len(turns) == 3 and "RuntimeError" in caplog.text and "ZEBRAQUARTZ" not in caplog.text


def test_the_settings(monkeypatch):
    monkeypatch.setenv("HUB_SORTER", "shadow")
    monkeypatch.setenv("HUB_SORTER_ACCOUNTS", "/a, /b")
    s = Settings()
    assert (s.sorter, s.sorter_accounts, s.sorter_claude) == ("shadow", ["/a", "/b"], "claude")
    monkeypatch.delenv("HUB_SORTER")
    monkeypatch.delenv("HUB_SORTER_ACCOUNTS")
    assert (Settings().sorter, Settings().sorter_accounts) == ("off", [])


@pytest.mark.parametrize(("level", "waits"), [(1, False), (2, False), (4, True)])
async def test_only_critical_memory_holds_a_session_back(level, waits, tmp_path, monkeypatch):
    (tmp_path / "level").write_text(str(level))
    monkeypatch.setenv("AGENT_JOBS_PRESSURE_FILE", str(tmp_path / "level"))
    assert await service.pressure_high() is waits
