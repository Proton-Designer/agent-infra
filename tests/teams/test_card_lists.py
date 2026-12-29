# ruff: noqa: F811
"""What the boards and lists show of a team's cards, and which moves they offer: open cards are never cut off, finished ones leave after
DONE_DAYS (still there on request), the console offers exactly the moves the hub does, and a lead can cancel any card of its team."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from hub.auth import scopes as sc
from hub.auth.deps import AuthContext
from hub.auth.tokens import in_seconds
from hub.console import home, loose, needs_card
from hub.dashboard import router as old_board
from hub.db.util import new_id
from hub.gates import evidence
from hub.mcp import teams_tools
from hub.teams import cardtruth, pipeline
from hub.teams.common import STAGES
from tests.console.test_console import HX, login
from tests.delivery.conftest import hub  # noqa: F401
from tests.teams.test_truth import E1, card, repo, setup, state_of  # noqa: F401

LEAD = "kg2-lead-1"


async def move(t, who, k, to, **kw):
    return await t.call(who, "PUT", f"/v1/tasks/{k}/stage", json={"stage": to, **kw})


async def block(t, k, kind="owner", on="ayman", who="e1", reason="which plan do you want?", **kw):
    r = await t.call(
        who,
        "POST",
        f"/v1/tasks/{k}/block",
        json={"on_kind": kind, "on_id": on, "reason": reason, **kw},
    )
    assert r.status_code == 200, r.text
    return r


async def at_stage(hub, t, title: str, stage: str) -> str:
    """A card brought to `stage` through the hub's own moves."""
    first = {"blocked": "in_progress", "complete": "review"}.get(stage, stage)
    k = await card(hub, t, title, first, "x")
    if stage == "blocked":
        await block(t, k)
    if stage == "complete":
        assert (await move(t, "e1", k, "complete")).status_code == 200
    return k


async def stage_of(t, k):
    p = (await t.call("owner", "GET", "/v1/teams/kg2/pipeline?include_complete=all")).json()
    return next((s for s, xs in p["stages"].items() for x in xs if x["id"] == k), None)


async def age(hub, k, days: float) -> None:
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE tasks SET updated_at=? WHERE message_id=?", (in_seconds(int(-days * 86400)), k)
        )


async def finished(hub, n: int, team: str = "kg2", state: str = "completed") -> None:
    room = (await hub.db.fetchone("SELECT room_id FROM teams WHERE id='kg2'"))["room_id"]
    async with hub.db.write() as c:
        for _ in range(n):
            i = new_id()
            await c.execute(
                "INSERT INTO messages(id, room_id, sender_id, kind, body, created_at) VALUES (?,?,?,'task','d',?)",
                (i, room, E1, in_seconds(0)),
            )
            await c.execute(
                "INSERT INTO tasks(message_id,state,team_id,title,updated_at) VALUES (?,?,?,'d',?)",
                (i, state, team, in_seconds(0)),
            )


async def team_status(hub, status: str, days: float = 0, team: str = "kg2") -> None:
    async with hub.db.write() as c:
        await c.execute("UPDATE teams SET status=? WHERE id=?", (status, team))
    async with hub.db.write() as c:  # after the trigger that stamps status_at
        await c.execute(
            "UPDATE teams SET status_at=? WHERE id=?", (in_seconds(int(-days * 86400)), team)
        )


# ------------------------------------------------------------------------------------------------ open cards are never cut off
@pytest.mark.parametrize("view,n", [("board", 1000), ("api", 500), ("api, all teams", 500)])
async def test_finished_cards_never_push_an_old_blocked_one_off_the_list(hub, repo, view, n):
    t = await setup(hub, repo)
    k = await at_stage(hub, t, "Old and blocked", "blocked")
    await age(hub, k, 30)
    other = "kg2"
    if (
        view == "api, all teams"
    ):  # another team's, even an archived one's, count against the same cap
        other = "gone"
        async with hub.db.write() as c:
            await c.execute(
                "INSERT INTO teams(id,name,host,status,created_at,updated_at) VALUES ('gone','Gone','mini','archived','x','x')"
            )
    await finished(hub, n, other, "completed" if other == "kg2" else "canceled")
    if view == "board":
        assert await stage_of(t, k) == "blocked"
        return
    team = "team=kg2&" if view == "api" else ""
    got = (await t.call("owner", "GET", f"/v1/tasks?{team}stage=blocked")).json()["tasks"]
    assert [x["id"] for x in got] == [k]


async def test_a_long_backlog_shows_its_oldest_card_too(hub, repo):
    t = await setup(hub, repo)
    k = await card(hub, t, "The oldest", "backlog")
    await age(hub, k, 60)
    await finished(hub, 200, state="submitted")
    assert await stage_of(t, k) == "backlog"


# ------------------------------------------------------------------------------------------------ finished cards leave after 7 days
@pytest.mark.parametrize("ended", ["completed", "failed", "canceled"])
async def test_a_card_finished_8_days_ago_is_on_no_board_or_list_and_there_on_request(
    hub, repo, ended, monkeypatch
):
    t = await setup(hub, repo)
    k, fresh = await at_stage(hub, t, "Long done", "complete"), None
    fresh = await at_stage(hub, t, "Just done", "complete")
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE tasks SET state=? WHERE message_id IN (?,?)",
            (ended, k, fresh),
        )
    await age(hub, k, 8)
    lead = AuthContext(LEAD, "claude_code", "local", "permanent", None, sc.ALL_SCOPES, "t")
    monkeypatch.setattr(teams_tools, "hub_ctx", lambda _: (lead, hub.app.state))
    con = await login(hub)

    async def seen(everything: bool) -> dict[str, tuple[list[str], int]]:
        q = "&include_complete=all" if everything else ""
        p = (await t.call("owner", "GET", f"/v1/teams/kg2/pipeline?x=1{q}")).json()
        api = (await t.call("owner", "GET", f"/v1/tasks?team=kg2&stage=complete{q}")).json()
        tool = await teams_tools.list_pipeline.__wrapped__(
            None, team="kg2", include_complete="all" if everything else "recent"
        )
        page = await loose.loose_tasks(hub.db, older=everything)
        ids = lambda xs: sorted(x["id"] for x in xs)  # noqa: E731
        return {
            "board": (ids(p["stages"]["complete"]), p["counts"]["complete"]),
            "api": (ids(api["tasks"]), len(api["tasks"])),
            "agents' tool": (ids(tool["tasks"]), tool["counts"]["complete"]),
            "tasks page": (ids(page["done"]), page["counts"]["complete"]),
        }

    assert set(map(json.dumps, (await seen(False)).values())) == {json.dumps([[fresh], 1])}
    assert set(map(json.dumps, (await seen(True)).values())) == {
        json.dumps([sorted([k, fresh]), 2])
    }
    # his page, on any device: gone, and back with one tick
    url = "/dashboard/fragments/loose-tasks?stage=complete"
    assert k not in (await con.get(url)).text and k in (await con.get(url + "&older=1")).text
    # the first board, by state
    cols = dict((await old_board.task_board(hub.db))["columns"])
    assert [x["id"] for x in cols[ended]] == [fresh]
    # nothing is deleted, and by its id it is always there
    assert (await t.call("e1", "GET", "/v1/teams/kg2/pipeline?include_complete=all")).json()
    assert (await hub.db.fetchone("SELECT COUNT(*) n FROM tasks"))["n"] == 2


async def test_a_reopened_card_is_an_open_card_again(hub, repo):
    t = await setup(hub, repo)
    k = await at_stage(hub, t, "Long done", "complete")
    await age(hub, k, 30)
    async with hub.db.write() as c:
        await c.execute("UPDATE tasks SET state='working' WHERE message_id=?", (k,))
    p = (await t.call("owner", "GET", "/v1/teams/kg2/pipeline")).json()
    assert [x["id"] for x in p["stages"]["in_progress"]] == [k]


async def test_one_constant_says_how_long(hub, repo, monkeypatch):
    t = await setup(hub, repo)
    k = await at_stage(hub, t, "Long done", "complete")
    await age(hub, k, 8)
    monkeypatch.setattr(cardtruth, "DONE_DAYS", 9)
    p = (await t.call("owner", "GET", "/v1/teams/kg2/pipeline")).json()
    assert p["counts"]["complete"] == 1 == (await loose.loose_tasks(hub.db))["counts"]["complete"]


# ------------------------------------------------------------------------------------------------ stopped and archived teams
@pytest.mark.parametrize(
    "status,days,shown",
    [("running", 0, True), ("stopped", 1, True), ("stopped", 8, False), ("archived", 0, False)],
)
async def test_the_cards_of_a_team_that_is_gone_leave_needs_you_and_home_as_they_leave_the_board(
    hub, repo, status, days, shown
):
    t = await setup(hub, repo)
    k = await at_stage(hub, t, "Team gone", "blocked")
    await team_status(hub, status, days)
    now = datetime.now(UTC)
    where = {
        "all teams": [
            x["id"]
            for x in (await t.call("owner", "GET", "/v1/tasks?stage=blocked")).json()["tasks"]
        ],
        "needs you": [
            x["task_id"] for x in (await t.call("owner", "GET", "/v1/needs-you")).json()["items"]
        ],
        "home": [r["task_id"] for r in await needs_card.task_rows(hub.db, "ayman", now)],
        "home, by agent": [
            k
            for c in (await home._gather(hub.db, "ayman", now))["agents"]
            for p in c["parts"]
            if p["type"] == "blocker"
        ],
    }
    assert {w: k in ids for w, ids in where.items()} == dict.fromkeys(where, shown)
    assert (
        await state_of(hub, k) == "input_required"
    )  # nothing is written: it is back when the team runs


# ------------------------------------------------------------------------------------------------ moves: one table
@pytest.mark.parametrize("frm", STAGES)
async def test_the_console_offers_exactly_the_moves_the_hub_does(hub, repo, frm):
    t = await setup(hub, repo)
    con = await login(hub)
    offered, done, by_api = set(), set(), set()
    for to in STAGES:
        if to == frm:
            continue
        for path in ("console", "api"):
            k = await at_stage(hub, t, f"{frm} {to} {path}", frm)
            if path == "console":
                page = (await con.get("/dashboard/fragments/work/teams/kg2/pipeline")).text
                mine = page.split(f'data-task="{k}"', 1)[1].split('data-moves="', 1)[1]
                offered = set(filter(None, mine.split('"', 1)[0].split(",")))
                d = {"stage": to}
                if to == "blocked":
                    d |= {"on_kind": "owner", "on_id": "ayman", "reason": "x"}
                r = await con.post(f"/dashboard/work/teams/kg2/tasks/{k}/move", data=d, headers=HX)
                (done.add(to) if r.status_code == 200 else None)
                assert await stage_of(t, k) == (to if r.status_code == 200 else frm)
            else:
                if to == "blocked":
                    r = await t.call(
                        "owner", "POST", f"/v1/tasks/{k}/block",
                        json={"on_kind": "owner", "on_id": "ayman", "reason": "x"},
                    )  # fmt: skip
                else:
                    r = await move(t, "owner", k, to, note="why")
                (by_api.add(to) if r.status_code == 200 else None)
    assert offered == done == by_api == set(pipeline.MOVES[frm])


async def test_a_card_that_follows_its_children_is_offered_only_what_a_hand_may_do(
    hub, repo, monkeypatch
):
    from hub.teams import derive
    from tests.teams.test_derive_parents import family

    t = await setup(hub, repo)
    con = await login(hub)
    monkeypatch.setattr(derive, "ON", True)
    parent, (one, _) = await family(hub, t)
    assert (await move(t, "e1", one, "in_progress")).status_code == 200

    async def offered() -> str:
        page = (await con.get("/dashboard/fragments/work/teams/kg2/pipeline")).text
        return page.split(f'data-task="{parent}"', 1)[1].split('data-moves="', 1)[1].split('"')[0]

    assert await offered() == "blocked"
    for to in ("backlog", "review", "complete"):
        assert (await move(t, "owner", parent, to, note="x")).status_code == 409
    await block(t, parent, who="lead")
    assert await offered() == "in_progress"
    assert (await move(t, "owner", parent, "in_progress")).status_code == 200


@pytest.mark.parametrize("to", ["in_progress", "review", "complete"])
async def test_a_card_that_asked_for_input_without_a_blocker_is_not_a_dead_end(hub, repo, to):
    """A connector reaches only update_task(input_required). The board shows such a card in progress, so it moves like one."""
    t = await setup(hub, repo)
    k = await card(hub, t, "Which one?", "in_progress")
    asked = await t.call("e1", "PUT", f"/v1/tasks/{k}", json={"state": "input_required"})
    assert asked.status_code == 200 and await stage_of(t, k) == "in_progress"
    assert (await move(t, "e1", k, to, note="go on")).status_code == 200
    assert (await stage_of(t, k), await state_of(hub, k)) == (
        to,
        {"in_progress": "working", "review": "review", "complete": "completed"}[to],
    )


# ------------------------------------------------------------------------------------------------ the lead cancels
@pytest.mark.parametrize("door", ["move_task", "update_task"])
@pytest.mark.parametrize("frm", ["backlog", "in_progress", "blocked", "review"])
async def test_the_lead_cancels_a_card_it_did_not_post_and_says_why(hub, repo, frm, door):
    t = await setup(hub, repo)
    r = await t.call(
        "owner", "POST", "/v1/teams/kg2/tasks", json={"title": "Posted by Ayman", "assignee": E1}
    )
    k = r.json()["id"]
    if frm != "backlog":
        assert (await move(t, "e1", k, "in_progress")).status_code == 200
    if frm == "blocked":
        await block(t, k)
    if frm == "review":
        assert (await move(t, "e1", k, "review")).status_code == 200

    async def cancel(who, note):
        if door == "move_task":
            return await move(t, who, k, "canceled", note=note)
        return await t.call(who, "PUT", f"/v1/tasks/{k}", json={"state": "canceled", "note": note})

    assert (await cancel("lead", None)).status_code == 422
    assert (await cancel("lead", "  ")).status_code == 422
    assert (await cancel("e2", "not mine")).status_code == 403
    assert (await cancel("outsider", "x")).status_code == 404
    assert (await cancel("lead", "replaced by another card")).status_code == 200
    assert await state_of(hub, k) == "canceled"
    left = await hub.db.fetchone(
        "SELECT 1 FROM task_blockers WHERE task_id=? AND resolved_at IS NULL", (k,)
    )
    said = await hub.db.fetchone(
        "SELECT agent_id, detail FROM audit_log WHERE action IN ('task.update','task.stage') AND target=?"
        " AND json_extract(detail,'$.to')='canceled'",
        (k,),
    )
    assert left is None and said["agent_id"] == LEAD and "replaced by another" in said["detail"]


async def test_a_lead_can_still_only_cancel_not_finish_somebody_elses_card(hub, repo):
    t = await setup(hub, repo)
    r = await t.call(
        "owner", "POST", "/v1/teams/kg2/tasks", json={"title": "Not the lead's", "assignee": E1}
    )
    k = r.json()["id"]
    assert (await move(t, "e1", k, "in_progress")).status_code == 200
    for state in ("completed", "failed", "review"):
        got = await t.call("lead", "PUT", f"/v1/tasks/{k}", json={"state": state, "note": "x"})
        assert got.status_code == 403


# ------------------------------------------------------------------------------------------------ a note of the hub is no proof
@pytest.mark.parametrize(
    "note,proof",
    [
        ("merged abc1234def56", True),
        ("deployed abc1234def56", True),
        ("merged nothing, words of an agent", False),
        ("merged abc1234 says the agent", False),
        ("deployed already", False),
        ("cleared: card 01ABC is complete", False),
    ],
)
async def test_only_what_the_git_sweep_writes_proves_a_card_done(hub, repo, note, proof):
    from hub.delivery import tasks as dtasks

    t = await setup(hub, repo)
    k = await card(hub, t, "No evidence", "in_progress")
    async with hub.db.write() as c:
        await dtasks._record_update(c, k, "system", "working", note, None)
    assert (await evidence.proof(hub.db, k, E1) == "") is proof


def test_the_cut_is_seven_days():
    at = datetime(2026, 12, 29, tzinfo=UTC)
    assert cardtruth.done_cut(at) == (at - timedelta(days=7)).isoformat(
        timespec="milliseconds"
    ).replace("+00:00", "Z")
