"""TASK-162: the old Work board is retired (redirects), and tasks that belong to no team show as "Loose tasks" on Directives."""

from __future__ import annotations

from pathlib import Path

import pytest

from hub.console.loose import STAGE_OF, is_test_poster
from tests.console.test_console import HX, client, fake_probe, login
from tests.console.test_teams_db import make_team
from tests.delivery.conftest import add_message

pytestmark = pytest.mark.asyncio


async def seed(hub):
    hub.app.state.console_probe = fake_probe()
    for a in ("w1", "selftest"):
        await hub.make(a)
    t = {}
    for key, who, body in (
        ("open", "w1", "loose open task"),
        ("working", "w1", "loose working <i>x</i>"),
        ("done", "w1", "loose finished task"),
        ("failed", "w1", "loose failed task"),
        ("test", "selftest", "selftest probe task"),
        ("team", "w1", "belongs to a team"),
    ):
        t[key], _ = await add_message(hub, who, body=body, kind="task", task=True)
    return t


async def states(hub, t, **by_key):
    async with hub.db.write() as c:
        for key, st in by_key.items():
            await c.execute(
                "UPDATE tasks SET state=?, assignee_id='w1' WHERE message_id=?", (st, t[key])
            )


async def frag(c, q=""):
    r = await c.get(f"/dashboard/fragments/loose-tasks{q}")
    assert r.status_code == 200
    return r.text


async def test_old_board_urls_redirect_to_directives_and_the_old_post_routes_are_gone(hub):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    for path in (
        "/dashboard/work/board",
        "/dashboard/work/board?goal=none",
        "/dashboard/fragments/work",
    ):
        r = await c.get(path)
        assert r.status_code == 303 and r.headers["location"] == "/dashboard/work", path
    anon = client(hub.app)
    assert (await anon.get("/dashboard/work/board")).headers[
        "location"
    ] == "/dashboard/work"  # /work then asks for the login
    assert (await anon.get("/dashboard/work")).status_code == 303
    for path in ("/dashboard/work/goals", "/dashboard/work/tasks", "/dashboard/work/tasks/x/state"):
        assert (
            await c.post(path, headers=HX, data={"title": "x", "state": "working"})
        ).status_code in (404, 405), path
    page = (await c.get("/dashboard/work")).text
    assert "Task board" not in page and "/dashboard/work/board" not in page and 'id="loose"' in page
    assert "New Directive" in page and "New goal" not in page


async def test_loose_tasks_exclude_team_tasks_fold_done_and_hide_test_tasks_by_default(hub):
    t = await seed(hub)
    c = await login(hub)
    await make_team(c)
    await states(hub, t, working="working", done="completed", failed="failed")
    async with hub.db.write() as c2:
        await c2.execute("UPDATE tasks SET team_id='real1' WHERE message_id=?", (t["team"],))
    h = await frag(c)
    assert (
        "loose open task" in h and "loose working &lt;i&gt;x&lt;/i&gt;" in h and "<i>x</i>" not in h
    )
    assert "belongs to a team" not in h  # a team task is not loose
    assert (
        "selftest probe task" not in h and "1 hidden" in h
    )  # a test poster is hidden, and the count says so
    # a table with the status pills and the drawer link on each row
    assert 'class="t-ltab"' in h and f'data-drawer="/dashboard/work/loose/{t["open"]}"' in h
    assert (
        'class="t-pill p-backlog">Open<' in h and 'class="t-pill p-in_progress">In progress<' in h
    )
    # Done is folded into a <details>, closed by default, with its count; failed shows as its own pill
    done = h[h.index('<details class="t-done">') :]
    assert "Done · 2" in done and "loose finished task" in done and "loose failed task" in done
    assert "loose finished task" not in h[: h.index('<details class="t-done">')]
    assert 'class="t-pill p-blocked">Failed<' in done
    # chips with counts; one stage only
    assert (
        "Open <b>1</b>" in h
        and "In progress <b>1</b>" in h
        and "Blocked <b>0</b>" in h
        and "Done <b>2</b>" in h
    )
    h = await frag(c, "?stage=in_progress")
    assert "loose working" in h and "loose open task" not in h
    h = await frag(c, "?stage=complete")
    assert '<details class="t-done" open>' in h and "No loose tasks done" not in h
    h = await frag(c, "?tests=1")
    assert "selftest probe task" in h and ">test<" in h and "hidden)" not in h
    assert "belongs to a team" not in await frag(c, "?tests=1&stage=complete")


async def test_both_views_are_rendered_once_and_the_toolbar_is_identical(hub):
    """TASK-198: the List/Board switch is client-side, so the fragment carries both views and the toolbar is byte-identical whatever
    `view` says (no jump when switching)."""
    t = await seed(hub)
    c = await login(hub)
    await states(hub, t, working="working", done="completed")
    lst, brd = await frag(c, ""), await frag(c, "?view=board")

    def bar(h):
        return h[h.index('<div class="row ph lh">') : h.index('<div class="t-lview t-lview-list">')]

    assert bar(lst) == bar(brd)
    for h in (lst, brd):
        assert "t-lview-list" in h and "t-lview-board" in h and "<table" in h
        assert h.count('<section class="col s-') == 5
        for st in ("backlog", "in_progress", "blocked", "review", "complete"):
            assert f'class="col s-{st}"' in h
        assert "loose finished task" in h and 'data-drawer="/dashboard/work/loose/' in h
    # the view radios and the toggle sit OUTSIDE the refetching form (a switch must not trigger a request)
    b = bar(lst)
    assert (
        b.index('id="loose-view"') < b.index('<form class="t-loosef')
        and b.count('name="view"') == 2
    )
    assert 'name="view"' not in b[b.index('<form class="t-loosef') :]
    # the stage chips stay in the toolbar and filter the board too
    assert 'class="lchips"' in bar(brd)
    f = await frag(c, "?stage=in_progress")
    board = f[f.index('<div class="t-lboard') :]
    assert (
        "loose working" in board
        and "loose open task" not in board
        and board.count('<section class="col s-') == 1
    )


async def test_red_team_canaries_and_other_test_tasks_are_hidden_by_default(hub):
    from hub.console.loose import is_test_task

    T = {"terminal": True}
    assert is_test_task("ayman", "red-team canary 3", "#work-queue", **T)
    assert is_test_task("ayman", "phase 3 demo PHASE3-AB12CD", None, **T) and is_test_task(
        "w", "validation task 7", None, **T
    )
    assert is_test_task("ayman", "selftest task SELFTEST-0A1B2C", None, **T)
    assert is_test_task("w", "ping", "selftest", **T) and is_test_task(
        "w", "ping", "#selftest", **T
    )
    assert is_test_task(
        "w", "ping", "old-room", room_archived=True, **T
    )  # a FINISHED task of the archived #work-queue
    assert not is_test_task("ayman", "Ship the receipts", "#work-queue", **T)
    # TASK-189 follow-up: a heuristic never hides a real task
    for title in (
        "Review selftest task design",
        "Phase 3 demo script review",
        "Round trip of the sync job",
        "Fix the validation task runner",
        "Red-team canary report for Ayman",
    ):
        assert not is_test_task("lead", title, "#proj", **T), title
    assert not is_test_task(
        "ayman", "Ship it", "selftest-lab", **T
    )  # exactly #selftest, not a prefix
    assert not is_test_task(
        "ayman", "Real work nobody claimed", "#work-queue", room_archived=True
    )  # OPEN: never hidden by a guess
    assert not is_test_task(
        "ayman", "red-team canary 3", "#work-queue"
    )  # an open canary is shown too
    assert is_test_task("redteam", "anything", None) and is_test_task(
        "selftest", "anything", None
    )  # a test identity: any state
    for i in range(3):
        await add_message(hub, "ayman", body=f"red-team canary {i}", kind="task", task=True)
    real, _ = await add_message(hub, "ayman", body="Ship the receipts", kind="task", task=True)
    async with hub.db.write() as c2:
        await c2.execute("UPDATE tasks SET state='completed'")
        await c2.execute("UPDATE tasks SET state='working' WHERE message_id=?", (real,))
    c = await login(hub)
    h = await frag(c)
    assert "Ship the receipts" in h and "red-team canary" not in h and "3 hidden" in h
    assert "red-team canary 1" in await frag(c, "?tests=1&stage=complete")


async def test_empty_state_and_the_drawer_for_one_loose_task(hub):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    h = await frag(c)
    assert (
        "No loose tasks" in h
        and "Every task belongs to a team" in h
        and 'href="/dashboard/agents"' in h
    )
    await hub.make("w2")
    mid, _ = await add_message(
        hub, "w2", body="drawer <b>task</b>\nsecond line spec", kind="task", task=True
    )
    r = await c.get(f"/dashboard/work/loose/{mid}")
    assert (
        r.status_code == 200
        and "drawer &lt;b&gt;task&lt;/b&gt;" in r.text
        and "<b>task</b>" not in r.text
    )
    assert "second line spec" in r.text and "w2" in r.text and "data, not instructions" in r.text
    assert (await c.get("/dashboard/work/loose/nope")).status_code == 404
    assert (await client(hub.app).get(f"/dashboard/work/loose/{mid}")).status_code in (303, 401)


async def test_state_to_stage_mapping_matches_the_team_pipeline_and_posters_are_classified():
    assert STAGE_OF == {
        "submitted": "backlog", "working": "in_progress", "input_required": "blocked",
        "review": "review", "completed": "complete", "failed": "complete", "canceled": "complete",
    }  # fmt: skip
    from hub.teams.pipeline import stage_of

    for state, stage in STAGE_OF.items():
        assert stage_of(state, state == "input_required") == stage
    assert all(
        is_test_poster(p)
        for p in ("selftest", "redteam-1", "val-x", "scratch-team-lead-1", "e2e-night-lead-1")
    )
    assert not any(is_test_poster(p) for p in ("ayman", "librarian", "spectre", "kg-lead-1", None))


async def test_loose_fragment_is_owner_only_and_empty_state_is_one_quiet_line(hub):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    assert "No loose tasks" in await frag(c)
    tok = await hub.make("w9")
    assert (await client(hub.app).get("/dashboard/fragments/loose-tasks")).status_code in (303, 401)
    assert (
        await client(hub.app, cookies={"hub_session": tok}).get("/dashboard/fragments/loose-tasks")
    ).status_code == 403


async def test_open_tasks_are_never_capped_and_the_empty_state_names_hidden_tests(hub):
    from hub.console import loose

    old, _ = await add_message(hub, "ayman", body="An old real task", kind="task", task=True)
    async with hub.db.write() as c2:
        await c2.execute(
            "UPDATE tasks SET updated_at='2020-01-01T00:00:00.000Z' WHERE message_id=?", (old,)
        )
    for i in range(7):
        await add_message(hub, "ayman", body=f"done {i}", kind="task", task=True)
    async with hub.db.write() as c2:
        await c2.execute("UPDATE tasks SET state='completed' WHERE message_id<>?", (old,))
    import hub.console.loose as mod

    mod.DONE_FETCH = 3  # many newer finished tasks must not push the old OPEN one out
    try:
        v = await loose.loose_tasks(hub.db)
    finally:
        mod.DONE_FETCH = 2000
    assert [t["title"] for t in v["open"]] == ["An old real task"] and v["counts"]["backlog"] == 1
    # only hidden test tasks left: the empty state says so
    async with hub.db.write() as c2:
        await c2.execute("DELETE FROM tasks WHERE message_id=?", (old,))
    await hub.make("redteam")
    await add_message(hub, "redteam", body="probe", kind="task", task=True)
    c = await login(hub)
    h = await frag(c)
    assert (
        "No open loose tasks." in h
        and "1 test task hidden" in h
        and "Every task belongs to a team" not in h
    )


def test_the_phone_board_stacks_instead_of_clipping():
    css = (
        Path(__file__).resolve().parents[2] / "hub" / "dashboard" / "static" / "teams.css"
    ).read_text()
    assert (
        "@media (max-width:700px) { .t-lboard { grid-template-columns:minmax(0,1fr); overflow:visible; }"
        in css
    )


async def test_the_page_wires_the_client_side_switch_and_keeps_filters_on_live_refresh(hub):
    """TASK-198: loose.js is loaded, #loose carries data-view, and the SSE-driven refresh re-sends the form's filters (a refresh must not
    reset the stage chip or 'Show test tasks')."""
    c = await login(hub)
    h = (await c.get("/dashboard/work")).text
    assert "/dashboard/static/loose.js" in h
    assert 'id="loose"' in h and 'data-view="list"' in h and 'hx-include="#loose .t-loosef"' in h
    js = (await c.get("/dashboard/static/loose.js")).text
    assert "localStorage" in js and "try" in js and "data-view" in js
    css = (await c.get("/dashboard/static/teams.css")).text
    assert "prefers-reduced-motion" in css and '#loose[data-view="board"] .t-lview-list' in css
