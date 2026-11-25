# pyright: reportOptionalSubscript=false
"""TASK-193: tasks auto-link to the team's directive; no fake '0 of 0 · 100%'; the average ignores instant moves."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from hub.teams import pipeline, stats
from tests.teams.conftest import make_team
from tests.teams.test_migration_stats_files import _done, iso
from tests.teams.test_teams import _ctx


async def directive(t, title, team="kg2"):
    r = await t.call(
        "owner",
        "POST",
        "/v1/directives",
        json={"title": title, "definition_of_done": "done when done", "assign": {"team_id": team}},
    )
    assert r.status_code in (200, 201), r.text
    return r.json()["id"] if "id" in r.json() else r.json()["directive"]["id"]


async def add(t, title, who="lead", **body):
    r = await t.call(who, "POST", "/v1/teams/kg2/tasks", json={"title": title, **body})
    assert r.status_code == 201, r.text
    return r.json()


async def test_a_new_task_joins_the_teams_only_active_directive(hub):
    t = await make_team(hub)
    assert (await add(t, "no directive yet")).get(
        "directive_id"
    ) is None  # nothing to join: says why
    only = await directive(t, "Build and maintain it")
    tk = await add(t, "first")
    assert tk["directive_id"] == only and "directive_note" not in tk
    d = (await t.call("owner", "GET", f"/v1/directives/{only}")).json()
    d = d.get("directive", d)
    assert d["progress"] == {
        "done": 0,
        "total": 1,
    }  # the new task counts towards the directive (was "0 of 0")


async def test_no_directive_gives_a_note_and_an_explicit_id_always_wins(hub):
    t = await make_team(hub)
    tk = await add(t, "loose")
    assert tk["directive_id"] is None and "no active directive" in tk["directive_note"]
    await directive(t, "A")
    b = await directive(t, "B")
    tk = await add(t, "unclear")  # two active directives, nobody to decide by
    assert (
        tk["directive_id"] is None
        and "2 active directives" in tk["directive_note"]
        and "directive_id" in tk["directive_note"]
    )
    tk = await add(t, "explicit", directive_id=b)
    assert tk["directive_id"] == b and "directive_note" not in tk


async def test_with_several_directives_the_assignees_open_work_decides(hub):
    t = await make_team(hub)
    a, b = await directive(t, "A"), await directive(t, "B")
    e1 = "kg2-engineer-1"
    await add(t, "e1 under B", directive_id=b, assignee=e1)
    assert (await add(t, "e1 again", assignee=e1))[
        "directive_id"
    ] == b  # e1 works only under B: B (now 2 open)
    for i in range(3):
        await add(t, f"e1 under A {i}", directive_id=a, assignee=e1)  # A has 3 open, B 2
    assert (await add(t, "e1 more", assignee=e1))[
        "directive_id"
    ] == a  # a clear winner (A now 4, B 2)
    for i in range(2):
        await add(t, f"e1 under B {i}", directive_id=b, assignee=e1)  # 4 and 4
    assert (await add(t, "e1 tie", assignee=e1))["directive_id"] is None  # a tie is not guessed
    assert (await add(t, "e2 has none", assignee="kg2-engineer-2"))["directive_id"] is None


async def test_paused_or_done_directives_do_not_count(hub):
    t = await make_team(hub)
    old = await directive(t, "Old")
    r = await t.call("owner", "PATCH", f"/v1/directives/{old}", json={"status": "done"})
    assert r.status_code == 200, r.text
    cur = await directive(t, "Current")
    assert (await add(t, "x"))[
        "directive_id"
    ] == cur  # the done one is ignored: Current is the only active one


async def test_the_average_ignores_instant_moves(hub):
    await make_team(hub)
    base = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
    for k, took in enumerate(
        (timedelta(seconds=3), timedelta(seconds=45))
    ):  # backfills: backlog -> complete in seconds
        await _done(
            hub,
            "kg2",
            k,
            done_at=iso(base - timedelta(days=1)),
            claimed_at=iso(base - timedelta(days=1) - took),
        )
    ctx = await _ctx(hub, "ayman")
    s = await stats.team_stats(hub.db, ctx, "kg2", now=base)
    assert (
        s["finished_4w"] == 2 and s["avg_days_to_finish"] is None
    )  # nothing that counts: shown as "-"
    await _done(
        hub,
        "kg2",
        5,
        done_at=iso(base - timedelta(days=2)),
        claimed_at=iso(base - timedelta(days=2, hours=12)),
    )
    await _done(
        hub,
        "kg2",
        6,
        done_at=iso(base - timedelta(days=3)),
        claimed_at=iso(base - timedelta(days=3, minutes=1)),
    )  # exactly 60 s counts
    s = await stats.team_stats(hub.db, ctx, "kg2", now=base)
    assert s["avg_days_to_finish"] == round((0.5 + 60 / 86400) / 2, 2)


async def test_on_time_without_any_due_date_is_zero_of_zero_for_the_api(hub):
    await make_team(hub)
    base = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
    await _done(
        hub,
        "kg2",
        1,
        done_at=iso(base - timedelta(days=1)),
        claimed_at=iso(base - timedelta(days=2)),
    )
    s = await stats.team_stats(hub.db, await _ctx(hub, "ayman"), "kg2", now=base)
    assert s["on_time"] == {
        "n": 0,
        "m": 0,
    }  # the API keeps the facts; the console says "No due dates" (see tests/console)


async def test_auto_directive_function_directly(hub):
    t = await make_team(hub)
    assert await pipeline.auto_directive(hub.db, "kg2", None) == (
        None,
        "not linked: this team has no active directive",
    )
    d = await directive(t, "Only")
    assert await pipeline.auto_directive(hub.db, "kg2", None) == (d, "")


async def test_an_explicit_directive_must_belong_to_the_teams_own(hub):
    t = await make_team(hub)
    mine = await directive(t, "Mine")
    await make_team(hub, team_id="other", name="Other Team")
    theirs = await directive(t, "Theirs", team="other")
    r = await t.call(
        "lead", "POST", "/v1/teams/kg2/tasks", json={"title": "x", "directive_id": theirs}
    )
    assert r.status_code == 422 and "does not belong" in r.text  # another team's directive
    r = await t.call(
        "lead", "POST", "/v1/teams/kg2/tasks", json={"title": "x", "directive_id": "nope"}
    )
    assert r.status_code == 404
    r = await t.call(
        "lead", "POST", "/v1/teams/kg2/tasks", json={"title": "ok", "directive_id": mine}
    )
    assert r.status_code == 201 and r.json()["directive_id"] == mine
    # a directive assigned to the team through goal_assignees (not owned by it) is fine
    r = await t.call(
        "owner",
        "POST",
        "/v1/directives",
        json={"title": "Shared", "definition_of_done": "x", "assign": {"team_id": "kg2"}},
    )
    assert r.status_code == 201
    r = await t.call(
        "lead",
        "POST",
        "/v1/teams/kg2/tasks",
        json={"title": "shared", "directive_id": r.json()["id"]},
    )
    assert r.status_code == 201
