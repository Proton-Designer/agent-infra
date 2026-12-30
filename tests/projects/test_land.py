"""The sorter's way in: one conversation, one outcome, whatever happened meanwhile; and who then takes the turn."""

from __future__ import annotations

from datetime import UTC, datetime

from hub.domains import service as domains
from hub.items import store
from hub.owners.service import Owners
from hub.projects import service as projects
from tests.owners.conftest import Desk, db, desk, quiet_hours  # noqa: F401  (fixtures)
from tests.projects.conftest import AGENT, HIM, sorted_as

NOW = datetime(2027, 1, 6, 16, tzinfo=UTC)
WHY, LINE = "ZEBRAQUARTZ", "PELICANFLINT"


async def test_skip_does_nothing(w):
    assert await w.land(verdict="skip") is None
    assert await w.rows("SELECT * FROM project_things") == []
    assert await projects.list_projects(w.db) == []


async def test_nothing_of_a_message_but_its_one_line_is_stored(w):
    await domains.set_auto(w.db, HIM, w.work, True, NOW)
    pid = await w.land(domain_id=w.work, why=f"says {WHY}", summary=f"About {LINE}")
    await w.land(project_id=pid, why=WHY, summary=f"More {LINE}", aliases=(("mail-1", "m2"),))
    await w.land(verdict="unclear", new_name=None, why=WHY, aliases=(("mail-1", "m3"),))
    stored = await w.everything()
    assert [t for t, text in stored.items() if WHY in text] == []
    assert {t for t, text in stored.items() if LINE in text} <= {
        "project_things",
        "project_info",
        "items",
    }


async def test_a_new_task_goes_to_the_domains_owner_only_when_the_domain_is_auto(w):
    quiet = await w.land(domain_id=w.work)
    p = await w.get(quiet)
    assert (p.owners, p.domain, p.unclear) == ((), "Work", False)
    assert await w.inbox(w.atlas) == []
    await domains.set_auto(w.db, HIM, w.work, True, NOW)
    for n, more in enumerate(({"sure": False}, {"verdict": "context"}, {})):
        pid = await w.land(
            domain_id=w.work, new_name=f"Thing {n}", aliases=(("mail-1", f"x{n}"),), **more
        )
        assert (await w.get(pid)).owners == (() if more else (AGENT,))
    sent = await w.rows("SELECT sender FROM goal_deliveries")
    assert [r["sender"] for r in sent] == ["system"]


async def test_the_same_message_twice_lands_once(w):
    one = await w.land()
    assert await w.land() == one
    assert await w.land(new_name="Another name") == one
    assert len(await projects.list_projects(w.db)) == 1
    assert len(await w.rows("SELECT * FROM project_things")) == 1
    # a new message under the same name joins it
    assert await w.land(aliases=(("mail-1", "m2"),), new_name="RENEW THE LEASE") == one


async def test_two_domains_or_unclear_means_no_owner(w):
    await domains.set_auto(w.db, HIM, w.work, True, NOW)
    two = await w.land(domain_id=w.work, guesses=(w.home, "gone"))
    p = await w.get(two)
    assert p.unclear and p.owners == () and p.guesses == (w.work, w.home) and p.domain_id is None
    mine = await w.create(owners=[AGENT])
    doubt = await w.land(verdict="unclear", project_id=mine, aliases=(("mail-1", "m2"),))
    assert doubt != mine and (await w.get(doubt)).unclear
    await projects.change_owners(w.db, w.state, HIM, doubt, "add", AGENT, NOW)
    assert not (await w.get(doubt)).unclear


async def test_a_deleted_project_stays_deleted(w):
    pid = await w.land()
    await projects.delete(w.db, w.state, HIM, pid)
    assert await w.land() is None  # the message seen already
    for n, more in enumerate(({}, {"project_id": pid, "new_name": None})):
        new = await w.land(aliases=(("mail-1", f"n{n}"),), **more)
        assert new != pid and (await w.get(new)).unclear
    assert await projects.get(w.db, pid) is None


async def test_a_project_done_or_a_domain_deleted_meanwhile(w):
    pid = await w.create(owners=[AGENT])
    await projects.set_done(w.db, w.state, HIM, pid, True)
    late = await w.land(project_id=pid, new_name=None)
    assert late != pid and (await w.get(late)).unclear
    await domains.remove_domain(w.db, HIM, w.home)
    new = await w.land(domain_id=w.home, new_name="Roof", aliases=(("mail-1", "m2"),))
    assert (await w.get(new)).domain_id is None


async def test_a_crash_before_the_commit_leaves_nothing(w):
    try:
        async with w.db.write() as c:
            await projects.land(w.db, c, sorted_as(), datetime.now(UTC))
            raise RuntimeError("the batch dies")
    except RuntimeError:
        pass
    assert await w.rows("SELECT * FROM project_things") == []
    assert await w.land()


async def test_old_lines_of_projects_that_are_over_are_forgotten(w):
    pid = await w.land(at=datetime(2026, 1, 1, tzinfo=UTC))
    await projects.set_done(w.db, w.state, HIM, pid, True)
    await w.land(new_name="Else", aliases=(("mail-1", "m2"),))
    [old] = await w.rows("SELECT line FROM project_things WHERE goal_id=?", pid)
    assert old["line"] == ""


async def test_the_port_fits(w):
    port = projects.SorterProjects(w.db)
    assert port.ready
    pid = await w.create(domain_id=w.home)
    async with w.db.write() as c:
        assert await port.open_projects(c) == [projects.ProjectChoice(pid, "Taxes", w.home)]
        out = await port.land(c, sorted_as(), datetime.now(UTC))
    assert out.project_id


# ---- who takes the turn ----------------------------------------------------------------------------
async def _project(d: Desk, owner: str | None) -> str:
    async with d.w.db.write() as c:
        await c.execute(
            "INSERT INTO goals(id, title, status, created_at, updated_at, definition_of_done)"
            " VALUES ('p1','Lease','active','2027','2027','')"
        )
        if owner:
            await c.execute("INSERT INTO goal_assignees VALUES ('p1',?,NULL)", (owner,))
    return "p1"


async def test_a_projects_item_goes_to_the_projects_owner(desk: Desk):  # noqa: F811
    await _project(desk, "charlie")  # the lists would ask alpha first
    owners = Owners(
        desk.w.db, desk.w.sender, notifier=desk, mode="on", owners_of=projects.item_owners
    )
    desk.owners = owners
    async with desk.w.db.write() as c:
        await projects.land(desk.w.db, c, sorted_as(project_id="p1", new_name=None), desk.now)
    [thing] = [dict(r) for r in await desk.w.db.fetchall("SELECT * FROM project_things")]
    item = thing["item_id"]
    down = await owners.known_down(desk.now)
    async with desk.w.db.write() as c:
        posts = await owners.assign(c, item, {"mail"}, desk.now, down)
    await owners.publish(posts)
    assert (await desk.live(item))[0] == "charlie"
    assert all("Lease" not in said and "renew" not in said for said in await desk.said_to())
    # a thing of no project goes by the lists, as before
    other = await desk.item("g9")
    assert (await desk.live(other))[0] == "alpha"
    # over: the turn is taken back
    async with desk.w.db.write() as c:
        await projects._close_items(c, "p1", desk.now)
    await desk.tick()
    assert [t["result"] for t in await desk.turns(item)] == ["withdrawn"]


async def test_no_owner_no_item(desk: Desk):  # noqa: F811
    await _project(desk, None)
    async with desk.w.db.write() as c:
        await projects.land(desk.w.db, c, sorted_as(project_id="p1", new_name=None), desk.now)
        assert await store._all(c, "SELECT * FROM items") == []


async def test_undo_gives_the_owner_a_fresh_turn(w):
    pid = await w.create(owners=[AGENT])
    await w.land(project_id=pid, new_name=None)
    [before] = await w.rows("SELECT item_id FROM project_things")
    gone = await projects.delete(w.db, w.state, HIM, pid)
    [closed] = await w.rows("SELECT state FROM items WHERE id=?", before["item_id"])
    assert closed["state"] == "closed"
    await projects.undo(w.db, w.state, HIM, gone)
    [after] = await w.rows(
        "SELECT i.id, i.state FROM project_things t JOIN items i ON i.id=t.item_id"
    )
    assert after["id"] != before["item_id"] and after["state"] == "open"


async def test_a_reopening_taken_back_stops_what_arrived_meanwhile(w):
    pid = await w.create(owners=[AGENT])
    await projects.set_done(w.db, w.state, HIM, pid, True)
    again = await projects.set_done(w.db, w.state, HIM, pid, False)
    await w.land(project_id=pid, new_name=None)
    await projects.undo(w.db, w.state, HIM, again)
    [item] = await w.rows("SELECT state FROM items")
    assert item["state"] == "closed" and (await w.get(pid)).state == "done"


# ---- a mail the hub's own rules know already stays one entry -----------------------------------------
async def _mailbox(d: Desk) -> None:
    async with d.w.db.write() as c:
        await c.execute(
            "INSERT INTO sources(id, kind, label, account, state, collector, created_at, updated_at)"
            " VALUES ('mail-1','gmail','Mail','me','on','mail','','')"
        )


async def _landed(d: Desk, **kw) -> None:
    async with d.w.db.write() as c:
        await projects.land(d.w.db, c, sorted_as(**kw), d.now)


async def test_a_mail_on_the_board_stays_one_entry_and_goes_to_the_projects_owner(desk: Desk):  # noqa: F811
    await _mailbox(desk)
    await _project(desk, "charlie")
    desk.owners = Owners(
        desk.w.db, desk.w.sender, notifier=desk, mode="on", owners_of=projects.item_owners
    )
    item = await desk.item("m1")
    assert (await desk.live(item))[0] == "alpha"
    await _landed(desk, project_id="p1", new_name=None)
    await desk.tick()
    assert (await desk.live(item))[0] == "charlie"
    assert [t["result"] for t in await desk.turns(item)][0] == "withdrawn"
    assert len(await desk.w.db.fetchall("SELECT id FROM items WHERE kind='mail'")) == 1
    await desk.tick()
    assert len(await desk.turns(item)) == 2


async def test_who_accepted_a_mail_keeps_it(desk: Desk):  # noqa: F811
    await _mailbox(desk)
    await _project(desk, "charlie")
    desk.owners = Owners(
        desk.w.db, desk.w.sender, notifier=desk, mode="on", owners_of=projects.item_owners
    )
    item = await desk.item("m1")
    async with desk.w.db.write() as c:
        await c.execute(
            "UPDATE item_turns SET accepted_at=given_at, finish_by='2099' WHERE item_id=?", (item,)
        )
    await _landed(desk, project_id="p1", new_name=None)
    await desk.tick()
    assert (await desk.live(item))[0] == "alpha"
    assert len(await desk.w.db.fetchall("SELECT id FROM items WHERE kind='mail'")) == 1


async def test_a_mail_of_a_project_nobody_has_goes_by_the_lists(desk: Desk):  # noqa: F811
    await _mailbox(desk)
    desk.owners = Owners(
        desk.w.db, desk.w.sender, notifier=desk, mode="on", owners_of=projects.item_owners
    )
    item = await desk.item("m1", assign=False)
    await _landed(desk)
    await desk.tick()
    assert (await desk.live(item))[0] == "alpha"


async def test_only_an_open_mail_is_taken_never_a_call(desk: Desk):  # noqa: F811
    await _mailbox(desk)
    await _project(desk, "charlie")
    await desk.item(kind="calendar", aliases=(("gmail", "m1"),), assign=False)
    await _landed(desk, project_id="p1", new_name=None)
    done = await desk.item("m2", assign=False)
    async with desk.w.db.write() as c:
        await store.close(c, done, "done", "hub", desk.now)
    await _landed(desk, project_id="p1", new_name=None, aliases=(("mail-1", "m2"),))
    things = await desk.w.db.fetchall(
        "SELECT i.kind, i.state FROM project_things t JOIN items i ON i.id=t.item_id"
    )
    assert [tuple(t) for t in things] == [("mail", "open")] * 2


async def test_one_that_was_asked_keeps_a_mail_while_the_projects_owner_is_down(desk: Desk):  # noqa: F811
    await _mailbox(desk)
    await _project(desk, "charlie")
    desk.owners = Owners(
        desk.w.db, desk.w.sender, notifier=desk, mode="on", owners_of=projects.item_owners
    )
    item = await desk.item("m1")
    await _landed(desk, project_id="p1", new_name=None)
    await desk.owners.tick(desk.now, {"charlie"})
    assert (await desk.live(item))[0] == "alpha" and len(await desk.turns(item)) == 1
    await desk.owners.tick(desk.now, set())  # it is back
    assert (await desk.live(item))[0] == "charlie"
