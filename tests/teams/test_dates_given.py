"""A date that is given without a time is a day where Ayman is, through every way in (REST, the MCP tools, the console's form) and for
every kind of row (directive, task, a card's wait). A time that names its zone keeps its exact meaning. The host may be in any zone."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta

import pytest

from hub.console import timefmt
from hub.rooms.errors import HubError
from hub.teams import blockers, stats
from hub.teams import common as cm
from tests.mcp.conftest import Env, with_env
from tests.teams.conftest import make_team
from tests.teams.test_card_truth_c import put
from tests.teams.test_teams import _ctx
from tests.teams.test_teams_mcp import call, setup

END_OF_15 = "2030-01-16T05:59:59.000Z"  # 15 January 2030, 11:59:59 PM in Dallas


@pytest.fixture(params=["UTC", "Asia/Tokyo", "Pacific/Honolulu"])
def host_zone(monkeypatch, request):
    """The zone of the host that runs the hub, which must not matter."""
    monkeypatch.setenv("TZ", request.param)
    time.tzset()
    yield request.param
    monkeypatch.undo()
    time.tzset()


async def due(t, path, body, **more):
    r = await t.call("owner", "POST", path, json={**body, **more})
    return r.status_code, r.json().get("due_at") if r.status_code == 201 else r.text


DIRECTIVE = ("/v1/directives", {"title": "Ship", "definition_of_done": "live", "assign": {"team_id": "kg2"}})  # fmt: skip
TASK = ("/v1/teams/kg2/tasks", {"title": "Wire it"})


@pytest.mark.parametrize("path,body", [DIRECTIVE, TASK], ids=["directive", "task"])
async def test_a_due_date_means_the_same_on_a_directive_and_on_a_task(hub, host_zone, path, body):
    t = await make_team(hub)
    for given in ("2030-01-15", " 2030-01-15 ", "20300115", "2030-W03-2"):
        assert await due(t, path, body, due_at=given) == (201, END_OF_15), given
    for given, kept in (  # a time with its zone: that instant, never moved to a day
        ("2030-01-15T02:00:00Z", "2030-01-15T02:00:00.000Z"),
        ("2030-01-15T00:00:00+00:00", "2030-01-15T00:00:00.000Z"),
        ("2030-01-15T17:00:00-06:00", "2030-01-15T23:00:00.000Z"),
        ("2030-01-15T08:30:00.250+09:00", "2030-01-14T23:30:00.250Z"),
        ("2030-01-15T17:00:00", "2030-01-15T17:00:00.000Z"),  # none: UTC, as before
    ):
        assert await due(t, path, body, due_at=given) == (201, kept), given
    for bad in ("9999-12-31T23:59:59-06:00", "0001-01-01T00:00:00+14:00", "", "15/01/2030", 5, ["2030-01-15"]):  # fmt: skip
        code, said = await due(t, path, body, due_at=bad)
        assert code == 422 and "2027-01-15" in said, bad


@pytest.mark.parametrize(
    "day,start,end",
    [
        # the day the clocks go forward has 23 hours, the day they go back 25
        ("2027-03-14", "2027-03-14T06:00:00", "2027-03-15T04:59:59"),
        ("2027-11-07", "2027-11-07T05:00:00", "2027-11-08T05:59:59"),
        ("2028-02-29", "2028-02-29T06:00:00", "2028-03-01T05:59:59"),
    ],
)
def test_a_day_on_which_the_clocks_change_is_whole(host_zone, day, start, end):
    before = datetime.fromisoformat(f"{day}T00:00Z") - timedelta(days=9)
    assert blockers.date(day, at=before) == f"{start}.000Z"
    assert cm.due(day) == f"{end}.000Z"
    first, last = timefmt.day_given(day), timefmt.day_given(day, end=True)
    assert first and last and timefmt.d12(first) == timefmt.d12(last) == timefmt.d12(day)


def test_a_zone_whose_midnight_is_skipped_still_has_that_day(monkeypatch):
    monkeypatch.setenv("HUB_WAKE_TIMEZONE", "America/Havana")  # there 00:00 becomes 01:00
    start = timefmt.day_given("2027-03-14")
    assert start and timefmt.ymd(start) == "2027-03-14"


def test_a_date_that_cannot_be_is_refused_and_never_an_error(host_zone):
    for bad in ("9999-12-31T23:59-06:00", None, "2027-02-30", "date:2027-01-15"):
        with pytest.raises(HubError) as e:
            blockers.date(bad)
        assert e.value.status_code == 422


async def test_what_was_stored_as_it_was_given_is_read_the_same_way(hub):
    """Until now a task kept its due_at word for word, and an old goal has the date alone."""
    t = await make_team(hub)
    task = (await t.call("owner", "POST", TASK[0], json=TASK[1])).json()["id"]
    goal = (await t.call("owner", "POST", DIRECTIVE[0], json=DIRECTIVE[1])).json()["id"]
    await put(hub, "UPDATE tasks SET due_at='2030-01-15' WHERE message_id=?", task)
    await put(hub, "UPDATE goals SET due_at='2030-01-15' WHERE id=?", goal)
    [card] = (await t.call("e1", "GET", "/v1/teams/kg2/pipeline")).json()["stages"]["backlog"]
    assert card["id"] == task and card["due_at"] == END_OF_15
    assert (await t.call("e1", "GET", f"/v1/directives/{goal}")).json()["due_at"] == END_OF_15
    ctx = await _ctx(hub, "ayman")

    async def late(*at):
        now = datetime(*at, tzinfo=timefmt.ZoneInfo("America/Chicago"))  # type: ignore[misc]
        return (await stats.team_stats(hub.db, ctx, "kg2", now=now))["late"]

    # late the day after it, not in the evening before it (which is the 15th in UTC) nor on the day
    assert await late(2030, 1, 14, 20) == await late(2030, 1, 15, 23) == 0
    assert await late(2030, 1, 16, 0) == 2
    # a zone other than UTC, compared as a time and not letter by letter
    await put(hub, "UPDATE goals SET due_at=NULL")
    await put(hub, "UPDATE tasks SET due_at='2030-01-15T23:00:00-06:00' WHERE message_id=?", task)
    assert await late(2030, 1, 15, 22) == 0 and await late(2030, 1, 15, 23, 30) == 1


@pytest.mark.parametrize(
    "done_at,on_time",
    [
        ("2030-01-15T23:00:00Z", 1),  # 5 PM on the day
        ("2030-01-16T05:30:00Z", 1),  # 11:30 PM on the day
        (
            "2030-01-16T20:00:00Z",
            0,
        ),  # 2 PM the day after: the same date in UTC as the end of the day before
    ],
)
async def test_done_in_time_is_by_his_day(hub, done_at, on_time):
    t = await make_team(hub)
    _, stored = await due(t, *TASK, due_at="2030-01-15")
    await put(hub, "UPDATE tasks SET state='completed', updated_at=? WHERE due_at=?", done_at.replace("Z", ".000Z"), stored)  # fmt: skip
    got = await stats.team_stats(hub.db, await _ctx(hub, "ayman"), "kg2", now=datetime(2030, 1, 20, tzinfo=UTC))  # fmt: skip
    assert got["on_time"] == {"n": on_time, "m": 1}


async def test_a_card_that_waits_for_a_day(hub):
    """`until` and `on`: the start of that day, kept in UTC for the agents, and in his words in the note he reads on the card."""
    t = await make_team(hub)
    ahead = datetime.now(UTC) + timedelta(days=20)
    day = timefmt.ymd(ahead)
    start = timefmt.day_given(day)
    assert start
    stored = start.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    ways = (
        {"on_kind": "date", "on_id": day},
        {"on_kind": "agent", "on_id": "kg2-engineer-2", "until": f"date:{day}"},
    )
    for body in ways:
        k = (await t.call("lead", "POST", TASK[0], json={**TASK[1], "assignee": "kg2-engineer-1"})).json()["id"]  # fmt: skip
        r = await t.call("e1", "POST", f"/v1/tasks/{k}/block", json={**body, "reason": "the keys come then"})  # fmt: skip
        assert r.status_code == 200 and r.json()["blocker"]["until"] == f"date:{stored}", r.text
        [note] = [x["body"] for x in await hub.db.fetchall("SELECT body FROM messages WHERE thread_root=? AND kind='task_update' AND body LIKE '%keys come%'", (k,))]  # fmt: skip
        assert timefmt.at12(stored) in note and "12:00 AM CT" in note and stored not in note, note


@with_env
async def test_the_tools_read_a_date_the_same_way(env: Env):
    await setup(env)
    made, err = await call(
        env, "kg2-lead-1", "create_directive", title="Ship", definition_of_done="green", team="kg2", due_at="2030-01-15",
    )  # fmt: skip
    assert not err and made["due_at"] == END_OF_15
    moved, err = await call(env, "kg2-lead-1", "update_directive", directive_id=made["id"], due_at="2030-01-15T12:00:00-06:00")  # fmt: skip
    assert not err and moved["due_at"] == "2030-01-15T18:00:00.000Z"
    out, err = await call(env, "kg2-lead-1", "update_directive", directive_id=made["id"], due_at="soon")  # fmt: skip
    assert err and "2027-01-15" in str(out)
    card, _ = await call(env, "kg2-lead-1", "add_pipeline_task", team="kg2", title="Wire it", assignee="kg2-engineer-1")  # fmt: skip
    day = timefmt.ymd(datetime.now(UTC) + timedelta(days=20))
    await call(env, "kg2-engineer-1", "move_task", task_id=card["id"], stage="in_progress")
    parked, err = await call(env, "kg2-engineer-1", "move_task", task_id=card["id"], stage="backlog", note="later", until=day)  # fmt: skip
    start = timefmt.day_given(day)
    assert not err and start and datetime.fromisoformat(parked["parked_until"]) == start
