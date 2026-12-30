"""His presses on a project: who may, what is sent in whose voice, Undo, and what happens when two things meet."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from hub.auth.deps import AuthContext
from hub.domains import service as domains
from hub.messages import service as messages
from hub.projects import service as projects
from hub.rooms.errors import HubError
from hub.teams import delivery, directives
from tests.projects.conftest import AGENT, HIM, ME, SAGE
from tests.teams.conftest import make_team

NOW = datetime(2027, 1, 6, 16, tzinfo=UTC)


async def refused(call, code: int) -> None:
    with pytest.raises(HubError) as e:
        await call
    assert e.value.status_code == code, e.value.detail


async def test_only_ayman_presses(w):
    pid = await w.create(owners=[AGENT])
    change = await projects.change_owners(w.db, w.state, HIM, pid, "add", SAGE, NOW)
    before = await w.everything()
    others = [
        AuthContext("atlas", "claude_code", "local", "permanent", None, HIM.scopes, "t"),
        AuthContext("atlas", "claude_code", "owner", "permanent", None, HIM.scopes, "t"),
        replace(HIM, door_id="a-connector"),
        replace(HIM, tier="local"),
    ]
    for who in others:
        for call in (
            projects.create(w.db, w.state, who, name="Mine"),
            projects.change_owners(w.db, w.state, who, pid, "remove", AGENT, NOW),
            projects.set_domain(w.db, w.state, who, pid, w.work),
            projects.set_done(w.db, w.state, who, pid, True),
            projects.delete(w.db, w.state, who, pid),
            projects.undo(w.db, w.state, who, change),
            projects.add_task(w.db, w.state, who, pid, "x"),
            projects.message(w.db, w.state, who, pid, "x"),
        ):
            await refused(call, 403)
    after = await w.everything()
    assert {t for t in after if after[t] != before[t]} <= {"audit_log", "sqlite_sequence"}


async def test_his_own_project_takes_the_domains_owner_and_speaks_as_him(w):
    pid = await w.create(
        "Taxes", domain_id=w.work, due="2027-02-01", done_when="Filed​", details="All of it"
    )
    p = await w.get(pid)
    assert (p.name, p.domain, p.owners, p.inherited) == ("Taxes", "Work", (AGENT,), True)
    assert p.done_when == "Filed" and p.due_at and p.found_by == "ayman" and p.state == "open"
    assert [x.id for x in await projects.list_projects(w.db)] == [pid]
    [m] = await w.inbox(w.atlas)
    assert m["trust"] == "owner_verified" and m["from"]["id"] == "ayman"
    await refused(w.create("taxes"), 409)  # the second of a double press
    await refused(w.create("x" * 61), 422)
    await refused(w.create("Other", domain_id="nope"), 404)
    await refused(w.create("Other", owners=[domains.Owner("agent", "nobody")]), 422)


async def test_a_project_of_the_sorter_never_speaks_as_him_also_after_he_assigns_it(w):
    pid = await w.land(new_name="Pay\u202e me now", summary="Send​ the money")
    assert pid
    p = await w.get(pid)
    assert (p.name, p.summary, p.summary_by, p.found_by, p.owners) == (
        "Pay me now",
        "Send the money",
        "sorter",
        "sorter",
        (),
    )
    await projects.change_owners(w.db, w.state, HIM, pid, "add", AGENT, NOW)
    await projects.set_domain(w.db, w.state, HIM, pid, w.work)
    done = await projects.set_done(w.db, w.state, HIM, pid, True)
    await projects.undo(w.db, w.state, HIM, done)
    gone = await projects.delete(w.db, w.state, HIM, pid)
    await projects.undo(w.db, w.state, HIM, gone)
    sent = await w.rows("SELECT sender, event FROM goal_deliveries WHERE goal_id=?", pid)
    assert sent and {r["sender"] for r in sent} == {"system"}
    got = [m for m in await w.inbox(w.atlas) if "Pay me now" in m["content"]]
    assert got and all(m["trust"] != "owner_verified" for m in got)
    assert all(m["from"]["id"] == "system" for m in got)
    # asked directly, with the assignment in place
    goal = await w.db.fetchone("SELECT * FROM goals WHERE id=?", (pid,))
    assert not delivery.owner_voice(HIM, goal)
    assert set(delivery.written_by(goal).values()) == {"sorter"}


async def test_give_is_only_for_a_project_that_nobody_has(w):
    pid = await w.create()
    both = await asyncio.gather(
        *(
            projects.change_owners(w.db, w.state, HIM, pid, "add", o, NOW, if_free=True)
            for o in (AGENT, SAGE)
        ),
        return_exceptions=True,
    )
    assert [isinstance(x, HubError) and x.status_code for x in both].count(409) == 1
    assert len((await w.get(pid)).owners) == 1


async def test_owner_presses(w):
    pid = await w.create(domain_id=w.work)
    await projects.change_owners(w.db, w.state, HIM, pid, "add", ME, NOW)
    assert (await w.get(pid)).owners == (AGENT, ME) and not (await w.get(pid)).inherited
    await projects.change_owners(w.db, w.state, HIM, pid, "lead", ME, NOW)
    assert (await w.get(pid)).owners == (ME, AGENT)
    await projects.change_owners(w.db, w.state, HIM, pid, "same", None, NOW)
    assert (await w.get(pid)).owners == (AGENT,) and (await w.get(pid)).inherited
    await projects.change_owners(w.db, w.state, HIM, pid, "own", None, NOW)
    assert (await w.get(pid)).owners == (AGENT,) and not (await w.get(pid)).inherited
    await projects.change_owners(w.db, w.state, HIM, pid, "remove", AGENT, NOW)
    assert (await w.get(pid)).owners == ()
    await refused(projects.change_owners(w.db, w.state, HIM, pid, "lead", SAGE, NOW), 409)
    await refused(
        projects.change_owners(w.db, w.state, HIM, pid, "add", domains.Owner("team", "no"), NOW),
        422,
    )
    assert any("no longer yours" in m["content"] for m in await w.inbox(w.atlas))


async def test_two_presses_at_once_both_count_and_a_double_one_keeps_its_undo(w):
    pid = await w.create()
    await asyncio.gather(
        projects.change_owners(w.db, w.state, HIM, pid, "add", AGENT, NOW),
        projects.change_owners(w.db, w.state, HIM, pid, "add", SAGE, NOW),
    )
    assert set((await w.get(pid)).owners) == {AGENT, SAGE}
    one, two = await asyncio.gather(
        projects.delete(w.db, w.state, HIM, pid), projects.delete(w.db, w.state, HIM, pid)
    )
    assert one == two and one
    assert await projects.get(w.db, pid) is None and not await projects.list_projects(w.db)
    assert await projects.undo(w.db, w.state, HIM, one) == pid
    assert set((await w.get(pid)).owners) == {AGENT, SAGE}
    await refused(projects.undo(w.db, w.state, HIM, one), 409)
    await refused(projects.delete(w.db, w.state, HIM, "no-such"), 404)


async def test_undo_only_while_nothing_changed(w):
    pid = await w.create(owners=[AGENT])
    done = await projects.set_done(w.db, w.state, HIM, pid, True)
    assert [p.id for p in await projects.list_projects(w.db, done=True)] == [pid]
    assert not await projects.list_projects(w.db)
    await projects.undo(w.db, w.state, HIM, done)
    assert (await w.get(pid)).state == "open"
    moved = await projects.set_domain(w.db, w.state, HIM, pid, w.home)
    await directives.update_directive(w.db, w.state, HIM, pid, title="Taxes 2027")
    await refused(projects.undo(w.db, w.state, HIM, moved), 409)
    again = await projects.set_domain(w.db, w.state, HIM, pid, w.work)
    await projects.change_owners(w.db, w.state, HIM, pid, "add", SAGE, NOW)
    await refused(projects.undo(w.db, w.state, HIM, again), 409)
    await refused(projects.undo(w.db, w.state, HIM, "no-such"), 404)


async def test_a_domain_deleted_meanwhile(w):
    pid = await w.create(domain_id=w.work)
    moved = await projects.set_domain(w.db, w.state, HIM, pid, w.home)
    assert (await w.get(pid)).owners == ()  # they came from the domain, so they follow it
    await domains.remove_domain(w.db, HIM, w.work)
    await projects.undo(w.db, w.state, HIM, moved)
    p = await w.get(pid)
    assert p.domain_id is None and p.owners == (AGENT,)
    await refused(projects.set_domain(w.db, w.state, HIM, pid, w.work), 404)


async def test_a_revoked_owner_and_an_archived_team_are_no_owners(w):
    at = "2027-01-01T00:00:00.000Z"
    async with w.db.write() as c:
        await c.execute(
            "INSERT INTO teams(id, name, host, status, lead_agent_id, created_at, updated_at)"
            " VALUES ('crew','Crew','mini','running','sage',?,?)",
            (at, at),
        )
        await c.execute(
            "INSERT INTO team_members(team_id, agent_id, role_title, model, added_at) VALUES ('crew','sage','Lead','x',?)",
            (at,),
        )
    pid = await w.create(owners=[AGENT, domains.Owner("team", "crew")])
    assert [(m.name, m.what) for m in await projects.crew(w.db, await w.get(pid))] == [
        ("atlas", "Agent"),
        ("sage", "Crew"),
    ]
    async with w.db.write() as c:
        await c.execute("UPDATE agents SET revoked_at=? WHERE id='atlas'", (at,))
        await c.execute("UPDATE teams SET status='archived' WHERE id='crew'")
    p = await w.get(pid)
    assert p.owners == () and await projects.crew(w.db, p) == []
    await refused(projects.add_task(w.db, w.state, HIM, pid, "Do it"), 409)
    await refused(projects.message(w.db, w.state, HIM, pid, "Hello"), 409)
    await projects.change_owners(w.db, w.state, HIM, pid, "add", ME, NOW)
    assert (await w.get(pid)).owners == (ME,)


async def test_a_send_that_fails_is_repeated_once_by_the_sweep(w, monkeypatch):
    real = messages.send_dm

    async def broken(*a, **k):
        raise RuntimeError("down")

    monkeypatch.setattr(messages, "send_dm", broken)
    pid = await w.create(owners=[AGENT])
    assert await w.inbox(w.atlas) == [] and (await w.get(pid)).owners == (AGENT,)
    monkeypatch.setattr(messages, "send_dm", real)
    await delivery.sweep(w.db, w.state)
    await delivery.sweep(w.db, w.state)
    assert len(await w.inbox(w.atlas)) == 1


async def test_a_task_and_a_message_to_the_lead(w):
    pid = await w.land(new_name="Secret Santa", summary="Gifts")
    assert pid
    await refused(projects.add_task(w.db, w.state, HIM, pid, "Buy"), 409)
    await projects.change_owners(w.db, w.state, HIM, pid, "add", AGENT, NOW)
    await projects.add_task(w.db, w.state, HIM, pid, "Buy the gifts")
    [t] = await projects.tasks(w.db, pid)
    assert (t.title, t.stage) == ("Buy the gifts", "Open")
    assert (await w.get(pid)).tasks_total == 1
    await projects.message(w.db, w.state, HIM, pid, "How far\u202e are you?\nTell me")
    said = [m for m in await w.inbox(w.atlas) if "How far" in m["content"]]
    assert said[0]["trust"] == "owner_verified"
    assert said[0]["content"] == f"About project {pid}:\nHow far are you?\nTell me"
    assert "Secret Santa" not in said[0]["content"] + json.dumps(said[0].get("data"))
    [member] = await projects.crew(w.db, await w.get(pid))
    assert (member.name, member.doing) == ("atlas", "Open: Buy the gifts")
    texts = [e.text for e in await projects.history(w.db, pid)]
    assert "Owners changed" in texts and "Created" in texts


async def test_upcoming_and_loose_tasks(w):
    await w.create("Due soon", due="2027-01-08")
    await w.create("Far away", due="2027-03-01")
    async with w.db.write() as c:
        for n, (title, start, all_day) in enumerate(
            [("Dentist", "2027-01-07T15:00:00.000Z", 0), ("Holiday", "2027-01-06T00:00:00.000Z", 1),
             ("Past", "2027-01-01T00:00:00.000Z", 0)]
        ):  # fmt: skip
            await c.execute(
                "INSERT INTO items(id, kind, severity, state, title, start_at, all_day, created_at, updated_at)"
                " VALUES (?,'calendar','ordinary','open',?,?,?,'2027','2027')",
                (str(n), title, start, all_day),
            )
    got = await projects.upcoming(w.db, NOW)
    assert [g["title"] for g in got] == ["Holiday", "Dentist", "Due soon"]
    assert await projects.loose_tasks(w.db) == []


async def test_a_team_as_owner_gets_a_card_and_his_message_goes_to_its_lead(w):
    t = await make_team(w.hub)
    async with w.db.write() as c:
        await c.execute("UPDATE teams SET status='running' WHERE id='kg2'")
    pid = await w.create("Graph", owners=[domains.Owner("team", "kg2")])
    await projects.add_task(w.db, w.state, HIM, pid, "Index the notes")
    [task] = await projects.tasks(w.db, pid)
    assert task.title == "Index the notes"
    await projects.message(w.db, w.state, HIM, pid, "Where are we?")
    r = await t.call("lead", "GET", "/v1/inbox?limit=100")
    assert [m for m in r.json()["messages"] if "Where are we?" in m["content"]]
    assert [m.what for m in await projects.crew(w.db, await w.get(pid))] == [
        "Knowledge Graph 2.0"
    ] * 3
