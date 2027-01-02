"""WORK-PROJECTS W2: a task added to a project goes to the right one, and its project and deadline can be changed."""

from __future__ import annotations

import asyncio
import sqlite3

import pytest

from hub.auth import scopes as sc
from hub.auth.deps import AuthContext
from hub.rooms.errors import HubError
from hub.teams import directives, pipeline, project_tasks, reviews
from tests.teams.conftest import WORK, hub, make_team  # noqa: F401

pytestmark = pytest.mark.asyncio
OWNER = AuthContext("ayman", "human", "owner", "permanent", None, frozenset(sc.ALL_SCOPES), "t")
LEAD, E1 = "kg2-lead-1", "kg2-engineer-1"


def agent(name: str) -> AuthContext:
    return AuthContext(name, "claude_code", "local", "permanent", None, frozenset(WORK), "t")


async def project(hub, assign=None, title="Ship it") -> str:  # noqa: F811
    out = await directives.create_directive(
        hub.db, hub.app.state, OWNER, title=title, definition_of_done="it is done", assign=assign
    )
    return out["id"]


async def ownerless(hub, title="Ship it") -> str:  # noqa: F811
    """As a project waiting for a role is: it has nobody yet (one cannot be made with nobody)."""
    await hub.make("first-owner", scopes=WORK)
    pid = await project(hub, {"agent_ids": ["first-owner"]}, title)
    async with hub.db.write() as c:
        await c.execute("DELETE FROM goal_assignees WHERE goal_id=?", (pid,))
    return pid


async def add(hub, project_id, title="Write the page", **kw):  # noqa: F811
    return await project_tasks.add_project_task(
        hub.db, hub.app.state, kw.pop("ctx", OWNER), project_id, title, **kw
    )


async def row(hub, task_id):  # noqa: F811
    return await hub.db.fetchone(
        "SELECT t.*, m.data, m.room_id FROM tasks t JOIN messages m ON m.id=t.message_id WHERE t.message_id=?",
        (task_id,),
    )


async def refused(code: int, coro) -> str:
    with pytest.raises(HubError) as e:
        await coro
    assert e.value.status_code == code, e.value.detail
    return str(e.value.detail)


async def test_a_teams_project_puts_it_in_the_pipeline_with_the_lead_unless_one_is_chosen(hub):  # noqa: F811
    await make_team(hub)
    pid = await project(hub, {"team_id": "kg2"})
    out = await add(
        hub,
        pid,
        done_when="it loads",
        details="Links inside.",
        priority="high",
        due_at="2027-01-15",
    )
    r = await row(hub, out["id"])
    assert (r["team_id"], r["goal_id"], r["assignee_id"], r["priority"]) == (
        "kg2",
        pid,
        LEAD,
        "high",
    )
    assert r["due_at"].startswith("2027-01-16T05:59:59") and "Done when: it loads" in r["data"]
    assert "lead has it" in out["note"]
    chosen = await add(hub, pid, assignee=E1)
    assert (await row(hub, chosen["id"]))["assignee_id"] == E1 and chosen["note"] == f"{E1} has it."


async def test_only_he_may_name_somebody_who_is_not_on_the_project(hub):  # noqa: F811
    await make_team(hub)
    pid = await project(hub, {"team_id": "kg2"})
    await hub.make("helper", scopes=WORK)
    await refused(422, add(hub, pid, ctx=agent(LEAD), assignee="helper"))
    out = await add(hub, pid, assignee="helper")
    r = await row(hub, out["id"])
    assert (r["team_id"], r["goal_id"], r["assignee_id"]) == (
        None,
        pid,
        "helper",
    ) and "helper" in r["room_id"]


async def test_a_project_of_agents_goes_to_the_chosen_owner_or_the_first(hub):  # noqa: F811
    for name in ("sage", "duet"):
        await hub.make(name, scopes=WORK)
    pid = await project(hub, {"agent_ids": ["sage", "duet"]})
    assert (await add(hub, pid))["assignee_id"] == "sage"
    assert (await add(hub, pid, assignee="duet"))["assignee_id"] == "duet"


async def test_a_project_nobody_owns_keeps_the_task_until_an_owner_is_set(hub):  # noqa: F811
    pid = await ownerless(hub)
    out = await add(hub, pid, details="keep me", due_at="2027-01-15", priority="urgent")
    assert out["assignee_id"] is None and "waits for an owner" in out["note"]
    assert (await row(hub, out["id"]))["assignee_id"] is None
    await hub.make("sage", scopes=WORK)
    await directives.assign_directive(hub.db, hub.app.state, OWNER, pid, {"agent_ids": ["sage"]})
    assert (await row(hub, out["id"]))["state"] == "canceled"
    new = await hub.db.fetchone(
        "SELECT message_id FROM tasks WHERE goal_id=? AND state='submitted'", (pid,)
    )
    r = await row(hub, new["message_id"])
    assert (r["assignee_id"], r["priority"], r["title"]) == ("sage", "urgent", "Write the page")
    assert "keep me" in r["data"] and "sage" in r["room_id"]
    assert await project_tasks.hand_waiting(hub.db, hub.app.state, OWNER, pid) == []  # once


async def test_a_hand_over_that_cannot_be_posted_leaves_the_task_waiting(hub, monkeypatch):  # noqa: F811
    pid = await ownerless(hub)
    out = await add(hub, pid)
    await hub.make("sage", scopes=WORK)

    async def broken(*a, **kw):
        raise HubError(429, "slow down")

    monkeypatch.setattr(project_tasks, "add_project_task", broken)
    await directives.assign_directive(hub.db, hub.app.state, OWNER, pid, {"agent_ids": ["sage"]})
    assert (await row(hub, out["id"]))["state"] == "submitted"


async def test_with_no_project_it_is_the_chosen_agents_or_his(hub):  # noqa: F811
    await hub.make("sage", scopes=WORK)
    assert (await add(hub, None, assignee="sage"))["assignee_id"] == "sage"
    mine = await add(hub, None)
    assert mine["assignee_id"] == "ayman" and mine["note"] == "It's yours."
    await refused(422, add(hub, None, assignee="nobody-here"))


async def test_a_project_gone_meanwhile_and_bad_input_are_refused(hub):  # noqa: F811
    pid = await ownerless(hub)
    await directives.archive_directive(hub.db, hub.app.state, OWNER, pid)
    assert "not there any more" in await refused(404, add(hub, pid))
    await refused(422, add(hub, None, title="x" * 2001))
    await refused(422, add(hub, None, due_at="soon"))
    await refused(422, add(hub, None, priority="asap"))
    await refused(422, add(hub, None, done_when="x" * 301))
    odd = await add(
        hub, None, title='<img src=x onerror=alert(1)> "quoted"'
    )  # kept as text; the views escape it
    assert (await row(hub, odd["id"]))["title"].startswith("<img")


async def test_two_adds_at_once_are_two_tasks(hub):  # noqa: F811
    await make_team(hub)
    pid = await project(hub, {"team_id": "kg2"})
    a, b = await asyncio.gather(add(hub, pid, title="one"), add(hub, pid, title="two"))
    assert a["id"] != b["id"] and {(await row(hub, x["id"]))["title"] for x in (a, b)} == {
        "one",
        "two",
    }


async def test_moving_a_task_to_another_teams_project_hands_it_over(hub):  # noqa: F811
    await make_team(hub)
    await make_team(hub, "other", "Other team")
    first, second = (
        await project(hub, {"team_id": "kg2"}),
        await project(hub, {"team_id": "other"}, "Second"),
    )
    task = (await add(hub, first, assignee=E1))["id"]
    move = project_tasks.set_task_project
    await refused(404, move(hub.db, hub.app.state, agent(E1), task, second))  # not theirs to see
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO goal_assignees(goal_id, agent_id, team_id) VALUES (?,?,NULL)", (second, E1)
        )
    await refused(403, move(hub.db, hub.app.state, agent(E1), task, second))  # holder, not lead
    out = await move(hub.db, hub.app.state, OWNER, task, second)
    assert (out["team_id"], out["assignee_id"], out["project_id"]) == (
        "other",
        "other-lead-1",
        second,
    )
    assert "Other team" in out["note"] and out["id"] != task  # posted again in their room
    assert (await row(hub, task))["state"] == "canceled"
    again = await move(hub.db, hub.app.state, OWNER, out["id"], None)
    assert (again["id"], again["project_id"], again["team_id"]) == (out["id"], None, "other")


async def test_whoever_gets_a_moved_card_can_read_claim_and_hand_it_in(hub):  # noqa: F811
    await make_team(hub)
    other = await make_team(hub, "other", "Other team")
    first, second = (
        await project(hub, {"team_id": "kg2"}),
        await project(hub, {"team_id": "other"}, "Second"),
    )
    task = (await add(hub, first, assignee=E1, details="Read me.", priority="high"))["id"]
    await pipeline.move_task(hub.db, hub.app.state, agent(E1), task, "in_progress")
    new = (await project_tasks.set_task_project(hub.db, hub.app.state, OWNER, task, second))["id"]
    r = await row(hub, new)
    assert (r["assignee_id"], r["priority"], r["team_id"]) == ("other-lead-1", "high", "other")
    read = await other.call("lead", "GET", f"/v1/rooms/{r['room_id']}/messages")
    assert read.status_code == 200 and "Read me." in read.text, read.text
    claimed = await other.call("lead", "POST", f"/v1/tasks/{new}/claim")
    assert claimed.status_code == 200, claimed.text
    for body in ({"state": "working", "note": "half way"}, {"state": "review", "note": "done"}):
        put = await other.call("lead", "PUT", f"/v1/tasks/{new}", json=body)
        assert put.status_code == 200, put.text
    await refused(409, project_tasks.set_task_project(hub.db, hub.app.state, OWNER, new, first))


async def test_a_move_that_cannot_be_posted_leaves_the_card_as_it_was(hub, monkeypatch):  # noqa: F811
    await make_team(hub)
    await make_team(hub, "other", "Other team")
    first, second = (
        await project(hub, {"team_id": "kg2"}),
        await project(hub, {"team_id": "other"}, "Second"),
    )
    task = (await add(hub, first, assignee=E1))["id"]
    await pipeline.move_task(hub.db, hub.app.state, agent(E1), task, "in_progress")

    async def broken(*a, **kw):
        raise HubError(429, "slow down")

    monkeypatch.setattr(project_tasks, "add_project_task", broken)
    await refused(429, project_tasks.set_task_project(hub.db, hub.app.state, OWNER, task, second))
    r = await row(hub, task)
    assert (r["state"], r["assignee_id"], r["team_id"], r["goal_id"]) == (
        "working",
        E1,
        "kg2",
        first,
    )


async def test_a_waiting_task_moved_to_an_owned_project_goes_to_its_owner(hub):  # noqa: F811
    pid = await ownerless(hub)
    await hub.make("sage", scopes=WORK)
    owned = await project(hub, {"agent_ids": ["sage"]}, "Sage's")
    task = (await add(hub, pid))["id"]
    out = await project_tasks.set_task_project(hub.db, hub.app.state, OWNER, task, owned)
    assert out["assignee_id"] == "sage" and out["id"] != task
    assert "sage" in (await row(hub, out["id"]))["room_id"]


async def test_the_deadline_is_set_cleared_and_not_on_a_finished_task(hub):  # noqa: F811
    await make_team(hub)
    pid = await project(hub, {"team_id": "kg2"})
    task = (await add(hub, pid, assignee=E1))["id"]
    due = project_tasks.set_task_due
    assert (await due(hub.db, hub.app.state, OWNER, task, "2027-02-01"))["due_at"].startswith(
        "2027-02-02T05:59:59"
    )
    assert (await due(hub.db, hub.app.state, agent(E1), task, ""))["due_at"] is None
    await refused(
        404, due(hub.db, hub.app.state, agent("kg2-engineer-2"), task, "2027-02-01")
    )  # not theirs
    await pipeline.move_task(hub.db, hub.app.state, OWNER, task, "canceled")
    await refused(409, due(hub.db, hub.app.state, OWNER, task, "2027-02-01"))
    await refused(409, project_tasks.set_task_project(hub.db, hub.app.state, OWNER, task, None))


async def test_undo_takes_it_back_only_while_nobody_has_started(hub):  # noqa: F811
    await make_team(hub)
    pid = await project(hub, {"team_id": "kg2"})
    task = (await add(hub, pid, assignee=E1))["id"]
    await project_tasks.undo_add(hub.db, hub.app.state, OWNER, task)
    assert (await row(hub, task))["state"] == "canceled"
    started = (await add(hub, pid, assignee=E1))["id"]
    await pipeline.move_task(hub.db, hub.app.state, agent(E1), started, "in_progress")
    await refused(409, project_tasks.undo_add(hub.db, hub.app.state, OWNER, started))


async def test_a_member_of_the_cards_team_takes_the_same_card(hub):  # noqa: F811
    await make_team(hub)
    pid = await project(hub, {"team_id": "kg2"})
    task = (await add(hub, pid, assignee=E1))["id"]
    give = project_tasks.set_task_holder
    out = await give(hub.db, hub.app.state, OWNER, task, "kg2-engineer-2")
    assert (out["id"], out["assignee_id"], out["team_id"]) == (task, "kg2-engineer-2", "kg2")
    assert (await give(hub.db, hub.app.state, OWNER, task, "kg2-engineer-2"))[
        "note"
    ] == ""  # no change
    await refused(
        403, give(hub.db, hub.app.state, agent("kg2-engineer-2"), task, E1)
    )  # lead or him


async def test_somebody_outside_the_team_or_he_gets_it_posted_again(hub):  # noqa: F811
    await make_team(hub)
    await hub.make("helper", scopes=WORK)
    pid = await project(hub, {"team_id": "kg2"})
    task = (await add(hub, pid, assignee=E1, details="Read me."))["id"]
    give = project_tasks.set_task_holder
    out = await give(hub.db, hub.app.state, OWNER, task, "helper")
    r = await row(hub, out["id"])
    assert out["id"] != task and (r["assignee_id"], r["team_id"], r["goal_id"]) == (
        "helper",
        None,
        pid,
    )
    assert "helper" in r["room_id"] and "Read me." in r["data"] and out["note"] == "helper has it."
    mine = await give(hub.db, hub.app.state, OWNER, out["id"], "ayman")
    assert (mine["assignee_id"], mine["note"]) == ("ayman", "It's yours.")
    assert (await row(hub, out["id"]))["state"] == "canceled"


async def test_a_holder_that_cannot_be_given_work_leaves_it_where_it_is(hub):  # noqa: F811
    await make_team(hub)
    pid = await project(hub, {"team_id": "kg2"})
    task = (await add(hub, pid, assignee=E1))["id"]
    give = project_tasks.set_task_holder
    await refused(422, give(hub.db, hub.app.state, OWNER, task, "nobody-here"))
    r = await row(hub, task)
    assert (r["state"], r["assignee_id"]) == ("submitted", E1)
    await pipeline.move_task(hub.db, hub.app.state, OWNER, task, "canceled")
    await refused(409, give(hub.db, hub.app.state, OWNER, task, "ayman"))


async def test_holding_a_card_is_not_enough_to_hand_it_outside_the_team(hub):  # noqa: F811
    await make_team(hub)
    await hub.make("helper", scopes=WORK)
    task = (await add(hub, await project(hub, {"team_id": "kg2"}), assignee=E1))["id"]
    async with hub.db.write() as c:
        await c.execute("UPDATE tasks SET goal_id=NULL WHERE message_id=?", (task,))
    await refused(
        403, project_tasks.set_task_holder(hub.db, hub.app.state, agent(E1), task, "helper")
    )
    assert (await row(hub, task))["state"] == "submitted"


async def test_a_task_that_is_only_a_message_takes_its_title_from_it(hub):  # noqa: F811
    for name in ("sage", "duet"):
        await hub.make(name, scopes=WORK)
    task = (await add(hub, None, assignee="sage"))["id"]
    async with hub.db.write() as c:
        await c.execute("UPDATE tasks SET title=NULL WHERE message_id=?", (task,))
        await c.execute(
            "UPDATE messages SET data=NULL, body='Water the plants\nthe ones upstairs' WHERE id=?",
            (task,),
        )
    out = await project_tasks.set_task_holder(hub.db, hub.app.state, OWNER, task, "duet")
    assert (await row(hub, out["id"]))["title"] == "Water the plants the ones upstairs"


async def test_a_moved_card_keeps_its_checker_or_says_it_was_dropped(hub, monkeypatch):  # noqa: F811
    await make_team(hub)
    await make_team(hub, "other", "Other team")
    monkeypatch.setattr(reviews.truth, "ON", True)
    mine = await project(hub, {"team_id": "kg2"})
    theirs = await project(hub, {"team_id": "other"}, "Second")
    checker = "kg2-engineer-2"
    task = (await add(hub, mine, assignee=E1, reviewer=checker))["id"]
    out = await project_tasks.set_task_project(hub.db, hub.app.state, OWNER, task, theirs)
    assert f"checker was dropped: {checker}" in out["note"]
    seat = dict(  # the same move with a checker who sits in both teams
        await hub.db.fetchone(
            "SELECT * FROM team_members WHERE team_id='kg2' AND agent_id=?", (checker,)
        )
    )
    seat |= {"team_id": "other", "position": 9, "parent_agent_id": "other-lead-1"}
    async with hub.db.write() as c:
        await c.execute(
            f"INSERT INTO team_members({', '.join(seat)}) VALUES ({', '.join('?' * len(seat))})",
            tuple(seat.values()),
        )
    task = (await add(hub, mine, assignee=E1, reviewer=checker))["id"]
    out = await project_tasks.set_task_project(hub.db, hub.app.state, OWNER, task, theirs)
    assert "dropped" not in out["note"]
    assert [x["reviewer_id"] for x in await reviews.named(hub.db, out["id"])] == [checker]


@pytest.fixture
async def to_move(hub):  # noqa: F811
    """A card somebody works on, and the project of another team it is to go to."""
    await make_team(hub)
    await make_team(hub, "other", "Other team")
    first, second = (
        await project(hub, {"team_id": "kg2"}),
        await project(hub, {"team_id": "other"}, "Second"),
    )
    task = (await add(hub, first, assignee=E1))["id"]
    await pipeline.move_task(hub.db, hub.app.state, agent(E1), task, "in_progress")
    return task, second


async def rows(hub):  # noqa: F811
    got = await hub.db.fetchall(
        "SELECT message_id, state, assignee_id, team_id, goal_id FROM tasks ORDER BY message_id"
    )
    n = await hub.db.fetchone(
        "SELECT (SELECT COUNT(*) FROM messages) m, (SELECT COUNT(*) FROM audit_log) a"
    )
    return [tuple(r) for r in got], tuple(n)


@pytest.mark.parametrize("step", ["the old card", "the new card", "the commit"])
async def test_a_hub_that_stops_in_the_middle_of_a_move_leaves_the_one_card(
    hub,  # noqa: F811
    to_move,
    monkeypatch,
    step,
):
    """Whatever the hub had written when it stopped, the database is read as another process finds it afterwards."""
    task, second = to_move
    before = await rows(hub)

    class Stopped(BaseException):
        pass

    async def stop(*a, **kw):
        raise Stopped

    if step == "the old card":  # the new one is stored, the old one still open
        monkeypatch.setattr(project_tasks, "_cancel_in", stop)
    elif step == "the new card":  # the old one is cancelled, its line not written
        monkeypatch.setattr(project_tasks.dtasks, "_record_update", stop)
    else:  # everything is written, nothing committed
        real = project_tasks.audit
        file = (await hub.db.fetchone("PRAGMA database_list"))["file"]

        async def last(c, who, action, target, detail=None):
            await real(c, who, action, target, detail)
            if action == "task.project":
                with sqlite3.connect(file) as other:  # what anybody else sees meanwhile
                    assert other.execute(
                        "SELECT state FROM tasks WHERE message_id=?", (task,)
                    ).fetchone() == ("working",)
                raise Stopped

        monkeypatch.setattr(project_tasks, "audit", last)
    with pytest.raises(Stopped):
        await project_tasks.set_task_project(hub.db, hub.app.state, OWNER, task, second)
    assert await rows(hub) == before


@pytest.mark.parametrize(
    "fails", ["reading the new card", "telling the board", "the checker", "nothing"]
)
async def test_a_card_that_moved_is_no_error_whatever_fails_after_it(
    hub,  # noqa: F811
    to_move,
    monkeypatch,
    fails,
):
    """The move is written: the caller hears that and what did not work, and the new holder is told all the same."""
    task, second = to_move
    checker = "kg2-engineer-2"
    monkeypatch.setattr(reviews.truth, "ON", True)
    async with hub.db.write() as c:
        await c.execute("UPDATE tasks SET state='submitted' WHERE message_id=?", (task,))
    await reviews.request(hub.db, OWNER, task, checker, again=False)

    async def broken(*a, **kw):
        raise RuntimeError("the disk is full")

    if fails == "reading the new card":
        monkeypatch.setattr(pipeline, "get_task", broken)
    elif fails == "telling the board":
        monkeypatch.setattr(project_tasks.cm, "emit", broken)
    elif fails == "the checker":
        monkeypatch.setattr(reviews, "check_reviewer", broken)
    out = await project_tasks.set_task_project(hub.db, hub.app.state, OWNER, task, second)
    new = await row(hub, out["id"])
    assert (new["state"], new["team_id"], new["goal_id"]) == ("submitted", "other", second)
    assert new["assignee_id"] == out["assignee_id"] == "other-lead-1" and out["team_id"] == "other"
    assert (await row(hub, task))["state"] == "canceled"
    assert "Moved to the Other team team" in out["note"] and checker in out["note"]
    early = fails in ("reading the new card", "telling the board")
    assert ("It moved, but" in out["note"]) is early, out["note"]
    told = await hub.db.fetchall(
        "SELECT body FROM messages WHERE room_id LIKE 'dm:%' AND room_id LIKE '%other-lead-1%' AND body LIKE 'Yours now:%'"
    )
    assert len(told) == int(early) and all(out["id"] in r["body"] for r in told)


async def test_a_card_that_changes_while_it_is_moved_stays_and_no_second_one_appears(
    hub,  # noqa: F811
    to_move,
    monkeypatch,
):
    task, second = to_move
    real = pipeline.add_task

    async def meanwhile(*a, **kw):
        async with hub.db.write() as c:
            await c.execute("UPDATE tasks SET state='review' WHERE message_id=?", (task,))
        return await real(*a, **kw)

    monkeypatch.setattr(pipeline, "add_task", meanwhile)
    said = await refused(
        409, project_tasks.set_task_project(hub.db, hub.app.state, OWNER, task, second)
    )
    assert "changed meanwhile" in said
    cards, _ = await rows(hub)
    assert [(c[0], c[1]) for c in cards] == [(task, "review")]


async def test_a_new_card_is_never_seen_without_its_team_and_holder(hub, monkeypatch):  # noqa: F811
    await make_team(hub)
    pid = await project(hub, {"team_id": "kg2"})
    from hub.messages import service as messages

    seen = []
    real = messages.send_message

    async def after(*a, **kw):
        sent = await real(*a, **kw)
        r = await row(hub, sent["id"])
        seen.append((r["team_id"], r["assignee_id"], r["goal_id"]))
        return sent

    monkeypatch.setattr(messages, "send_message", after)
    await add(hub, pid, assignee=E1)
    await add(hub, None, assignee=E1)
    assert seen == [("kg2", E1, pid), (None, E1, None)]
