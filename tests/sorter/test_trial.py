"""BOARD F: what the sorter would do (the same as `land` then does), how often it was right, his mark (one write, once), what
it cost."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from hub.auth.deps import AuthContext
from hub.db.util import new_id
from hub.domains import service as domains
from hub.items.store import iso
from hub.projects import service as projects
from hub.rooms.errors import HubError
from hub.sorter import service, trial
from tests.at_once import at_once
from tests.delivery import conftest as delivery
from tests.projects import conftest as projects_world
from tests.projects.conftest import AGENT, HIM, ME, SAGE, World, sorted_as

hub, w = delivery.hub, projects_world.w  # fixtures

NOW = datetime(2027, 1, 6, 18, tzinfo=UTC)
WORDS = "OSPREYMARBLE"
NOT_HIM = (
    AuthContext("atlas", "claude_code", "owner", "permanent", None, frozenset({"admin"}), "t"),
    AuthContext("ayman", "claude_code", "owner", "permanent", None, frozenset({"admin"}), "t"),
)


async def record(world: World, *, ago: timedelta = timedelta(), **kw: Any) -> str:
    """A result as hub/sorter/service._record leaves it in the trial."""
    s = sorted_as(**kw)
    result_id, at = new_id(), iso(NOW - ago)
    async with world.db.write() as c:
        await c.execute(
            "INSERT INTO sort_results(id, batch_id, source_id, thread_id, outside_ids, verdict, domain_id, project_id,"
            " new_project, summary, why, sure, guesses, categories, sender, landed, at, sorted_at)"
            " VALUES (?,'b',?,?,?,?,?,?,?,?,?,?,?,?,'Dana',0,?,?)",
            (result_id, s.aliases[0][0], f"t-{result_id}", json.dumps([a[1] for a in s.aliases]), s.verdict,
             s.domain_id, s.project_id, s.new_name, s.summary, s.why, int(s.sure), json.dumps(s.guesses),
             json.dumps(s.categories), at, at),
        )  # fmt: skip
    return result_id


async def one(world: World, result_id: str, **kw: Any) -> trial.Result:
    page = await trial.results(world.db, NOW, show="all", limit=100, **kw)
    return next(r for r in page.rows if r.id == result_id)


async def would(world: World, **kw: Any) -> str:
    return (await one(world, await record(world, **kw))).would


def mail(n: str) -> tuple[tuple[str, str], ...]:
    return (("mail-1", n),)


async def test_what_it_would_do_with_something_new(w):
    start = "Would start a project “Renew the lease”"
    assert await would(w, domain_id=w.work) == f"{start} and ask you who takes it: Work is not switched on."  # fmt: skip
    await domains.set_auto(w.db, HIM, w.work, True, NOW)
    await domains.set_auto(w.db, HIM, w.home, True, NOW)
    assert await would(w, domain_id=w.work) == f"{start} and give it to atlas."
    assert await would(w, domain_id=w.work, sure=False) == f"{start} and ask you who takes it: it isn’t sure."  # fmt: skip
    assert await would(w, domain_id=w.home) == f"{start} and ask you who takes it: Home has no owner."  # fmt: skip
    await domains.set_owners(w.db, HIM, w.home, [ME, SAGE], NOW)
    assert await would(w, domain_id=w.home) == f"{start} and give it to you and sage."
    assert await would(w, domain_id=w.work, verdict="context") == f"{start} to keep track, and wake nobody."  # fmt: skip
    assert await would(w, verdict="skip", new_name=None) == "Would skip it."
    assert await would(w, verdict="unclear", domain_id=w.work, guesses=(w.home,)) == "Would ask you: it could be Work or Home."  # fmt: skip
    assert await would(w, verdict="unclear", domain_id=w.work) == "Would ask you: maybe Work."
    assert await would(w, verdict="unclear") == "Would ask you: it fits no domain."
    assert await would(w, domain_id="gone", new_name=None) == "Would start a project “The landlord asks to renew” and ask you who takes it: it has no domain."  # fmt: skip


async def test_what_it_would_do_with_a_project_there_is(w):
    mine = await w.create("Taxes", owners=[AGENT])
    free = await w.create("Garden")
    again = {"project_id": mine, "new_name": None}
    assert await would(w, **again) == "Would add a line to the project “Taxes” and give atlas a turn."  # fmt: skip
    row = await record(w, **again)
    assert (await one(w, row, owners_on=False)).would.endswith("handing out turns is off.")
    assert await would(w, **again, verdict="context") == "Would add a line to the project “Taxes” and wake nobody."  # fmt: skip
    assert await would(w, project_id=free, new_name=None) == "Would add a line to the project “Garden” and wake nobody: no agent has it."  # fmt: skip
    # the same name joins it
    assert await would(w, new_name="TAXES") == "Would add a line to the project “Taxes” and give atlas a turn."  # fmt: skip
    # doubt is not put into a project that has its owner
    assert (await would(w, **again, verdict="unclear")) == "Would ask you: it fits no domain."
    await projects.delete(w.db, w.state, HIM, mine)
    assert await would(w, **again) == "Would ask you: you deleted a project on this subject."
    assert await would(w, new_name="Taxes") == "Would ask you: you deleted a project on this subject."  # fmt: skip
    assert await would(w, project_id="nothing", new_name=None) == "Would ask you: its project is over by now."  # fmt: skip


async def test_would_says_what_land_then_does(w):
    """The sentences against the real `land`, each case on its own message."""
    await domains.set_auto(w.db, HIM, w.work, True, NOW)
    mine = await w.create("Taxes", owners=[AGENT])
    cases = [
        {"domain_id": w.work, "new_name": "One"},
        {"domain_id": w.work, "new_name": "Two", "sure": False},
        {"domain_id": w.home, "new_name": "Three"},
        {"domain_id": w.work, "new_name": "Four", "guesses": (w.home,)},
        {"domain_id": w.work, "new_name": "Five", "verdict": "context"},
        {"project_id": mine, "new_name": None},
        {"new_name": "Six", "verdict": "unclear"},
    ]
    for n, case in enumerate(cases):
        kw = {**case, "aliases": mail(f"c{n}")}
        said = (await one(w, await record(w, **kw))).would
        before = {p.id for p in await projects.list_projects(w.db)}
        pid = await w.land(**kw)
        assert pid
        p = await w.get(pid)
        assert (pid not in before) == said.startswith(("Would start", "Would ask")), (case, said)
        if said.startswith("Would ask"):
            assert p.unclear, (case, said)
        if said.startswith("Would start"):
            assert not p.unclear and bool(p.owners) == ("give it to atlas" in said), (case, said)
    # and once it is in a project, nothing new
    seen = await record(w, project_id=mine, new_name=None, aliases=mail("c5"))
    assert (await one(w, seen)).would == "Would do nothing new: a project has these messages already."  # fmt: skip


async def test_one_that_landed_is_told_in_the_past(w):
    await domains.set_auto(w.db, HIM, w.work, True, NOW)
    first = await record(w, domain_id=w.work)
    async with w.db.write() as c:
        pid = (await projects.land(w.db, c, sorted_as(domain_id=w.work), NOW)).project_id
        await c.execute("UPDATE sort_results SET landed=1, project_id=? WHERE id=?", (pid, first))
    r = await one(w, first)
    assert r.would == "Started the project “Renew the lease”. It is with atlas now."
    later = await record(w, ago=timedelta(hours=-1), project_id=pid, new_name=None)
    async with w.db.write() as c:
        await c.execute("UPDATE sort_results SET landed=1 WHERE id=?", (later,))
    assert (await one(w, later)).would == "Added a line to the project “Renew the lease”."
    assert pid
    await projects.delete(w.db, w.state, HIM, pid)
    assert (await one(w, first)).would == "Went into a project you have since deleted."


async def test_a_domain_deleted_meanwhile(w):
    await domains.set_auto(w.db, HIM, w.work, True, NOW)
    row = await record(w, domain_id=w.work)
    await trial.mark(w.db, HIM, row, False, NOW, domain_id=w.home)
    await domains.remove_domain(w.db, HIM, w.work)
    await domains.remove_domain(w.db, HIM, w.home)
    r = await one(w, row)
    assert (r.domain, r.belongs, r.mark) == ("", "", "wrong")
    assert r.would.endswith("it has no domain.")
    numbers = await trial.accuracy(w.db, NOW, None)
    assert [(x.name, x.sorted, x.right) for x in numbers.rows] == [("Removed domains", 1, 0)]
    with pytest.raises(HubError) as e:
        await trial.mark(w.db, HIM, row, False, NOW, domain_id=w.home)
    assert e.value.status_code == 422


async def test_the_list_filters_and_pages_by_a_stable_cursor(w):
    ids = [await record(w, ago=timedelta(minutes=n // 2), domain_id=w.work) for n in range(5)]
    skip = await record(w, ago=timedelta(hours=1), verdict="skip", domain_id=w.work)
    doubt = await record(w, ago=timedelta(hours=2), verdict="unclear")
    every = [*ids, skip, doubt]
    seen: list[str] = []
    cursor = ""
    for _ in range(10):
        page = await trial.results(w.db, NOW, limit=2, before=cursor)
        seen += [r.id for r in page.rows]
        cursor = page.older
        if not cursor:
            break
    assert sorted(seen) == sorted(every) and len(seen) == len(every)
    await trial.mark(w.db, HIM, ids[0], True, NOW)

    async def got(**kw: Any) -> set[str]:
        return {r.id for r in (await trial.results(w.db, NOW, **kw)).rows}

    assert await got() == set(every) - {ids[0]}
    assert await got(keep=ids[0]) == set(every)
    assert await got(show="marked") == {ids[0]}
    assert await got(show="all", domain=w.work) == set(ids)
    assert await got(domain="skip") == {skip} and await got(domain="unclear") == {doubt}
    for bad in ("x", "x|y", f"{iso(NOW)}|' OR 1=1"):
        assert await got(before=bad) == set(every) - {ids[0]}


async def test_accuracy_counts_what_the_sorter_chose(w):
    part = await domains.add_domain(w.db, HIM, "Payroll", NOW, parent_id=w.work)
    for right in (True, True, False, None):
        row = await record(w, domain_id=w.work)
        if right is not None:
            await trial.mark(w.db, HIM, row, right, NOW)
    await trial.mark(w.db, HIM, await record(w, domain_id=part), True, NOW)
    await trial.mark(w.db, HIM, await record(w, verdict="skip", domain_id=w.work), False, NOW)
    await record(w, verdict="unclear")
    await record(w, domain_id=w.home, ago=timedelta(days=10))
    a = await trial.accuracy(w.db, NOW, None)
    got = {r.name: (r.sorted, r.marked, r.right, r.share) for r in a.rows}
    assert got == {
        "Work": (4, 3, 2, 2 / 3),
        "Work › Payroll": (1, 1, 1, 1.0),
        "Home": (1, 0, 0, None),
        "Unclear": (1, 0, 0, None),
        "Skipped": (1, 1, 0, 0.0),
    }
    assert (a.total.sorted, a.total.marked, a.total.right) == (8, 5, 3)
    week = await trial.accuracy(w.db, NOW, 7)
    assert week.total.sorted == 7 and (await trial.accuracy(w.db, NOW, 30)).total.sorted == 8


async def examples(world: World) -> list[tuple[Any, ...]]:
    rows = await world.rows("SELECT domain_id, project_id, about, active FROM sort_examples ORDER BY id")  # fmt: skip
    return [tuple(r.values()) for r in rows]


async def marked(world: World, result_id: str) -> str | None:
    return (await world.rows("SELECT mark FROM sort_results WHERE id=?", result_id))[0]["mark"]


async def test_a_mark_and_its_correction(w):
    mine = await w.create("Taxes")
    row = await record(w, domain_id=w.work, project_id=mine, new_name=None, summary=WORDS)
    await trial.mark(w.db, HIM, row, False, NOW, domain_id=w.home)
    # the project of the wrong domain is not taught
    assert await examples(w) == [(w.home, None, WORDS, 1)]
    assert await marked(w, row) == "wrong"
    await trial.mark(w.db, HIM, row, False, NOW, domain_id=w.home)
    assert len(await examples(w)) == 1
    await trial.mark(w.db, HIM, row, False, NOW, domain_id=w.work)
    assert [(e[0], e[3]) for e in await examples(w)] == [(w.home, 0), (w.work, 1)]
    await trial.mark(w.db, HIM, row, None, NOW)
    assert await marked(w, row) is None
    assert [e[3] for e in await examples(w)] == [0, 0]
    await trial.mark(w.db, HIM, row, True, NOW, domain_id=w.home)  # right takes no correction
    assert len(await examples(w)) == 2 and await marked(w, row) == "right"
    assert (await w.rows("SELECT marked_at FROM sort_results"))[0]["marked_at"] == iso(NOW)


async def test_two_presses_at_once_keep_one_correction(w):
    row = await record(w, domain_id=w.work)

    def press() -> Any:
        return trial.mark(w.db, HIM, row, False, NOW, domain_id=w.home)

    await at_once(w.db, press(), press(), press())
    assert [e[3] for e in await examples(w)] == [1]


async def test_stopped_in_between_there_is_neither(w, monkeypatch):
    row = await record(w, domain_id=w.work)

    async def dies(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("the hub stopped")

    monkeypatch.setattr(trial, "audit", dies)
    with pytest.raises(RuntimeError):
        await trial.mark(w.db, HIM, row, False, NOW, domain_id=w.home)
    assert await examples(w) == [] and await marked(w, row) is None


async def test_only_him_and_only_what_is_there(w, caplog):
    row = await record(w, domain_id=w.work, summary=WORDS, why=WORDS)
    for who in NOT_HIM:
        with pytest.raises(HubError) as e:
            await trial.mark(w.db, who, row, False, NOW, domain_id=w.home)
        assert e.value.status_code == 403
    assert await examples(w) == [] and await marked(w, row) is None
    with caplog.at_level(logging.INFO):
        await trial.mark(w.db, HIM, row, False, NOW, domain_id=w.home)
        async with w.db.write() as c:
            await c.execute("DELETE FROM sort_results")
        with pytest.raises(HubError) as e:
            await trial.mark(w.db, HIM, row, True, NOW)
        assert e.value.status_code == 404 and WORDS not in str(e.value.detail)
    audit = str(await w.rows("SELECT * FROM audit_log"))
    assert "sorter.mark" in audit and WORDS not in audit and WORDS not in caplog.text


async def test_the_next_session_is_shown_the_correction(w):
    row = await record(w, domain_id=w.work, summary="A payslip")
    await trial.mark(w.db, HIM, row, False, datetime.now(UTC), domain_id=w.home)
    sorting: service.Sorting = w.state.board.sorting
    got = await sorting._corrections({"mail-1"})  # noqa: SLF001
    assert got == ({"about": "A payslip", "domain_id": w.home, "project_id": None},)


async def test_what_it_cost(w):
    async def batch(ago: timedelta, state: str, code: str, seconds: float | None) -> None:
        async with w.db.write() as c:
            await c.execute(
                "INSERT INTO sort_batches(id, state, started_at, lease_until, conversations, result_code, tokens_in,"
                " tokens_out, seconds) VALUES (?,?,?,'',2,?,?,?,?)",
                (new_id(), state, iso(NOW - ago), code, 1000 if seconds else None, 100 if seconds else None, seconds),
            )  # fmt: skip

    await batch(timedelta(hours=1), "done", "ok", 3.0)
    await batch(timedelta(hours=2), "failed", "limit", 1.0)
    await batch(timedelta(days=1), "done", "ok", 3.0)
    await batch(timedelta(days=2), "expired", "lease", None)
    await batch(timedelta(days=8), "done", "ok", 3.0)
    async with w.db.write() as c:
        await c.execute(
            "INSERT INTO sources(id, kind, label, account, state, collector, created_at, updated_at) VALUES ('mail-1','gmail','Mail','a','on','gmail:mail-1','','')"
        )
        for n, state in enumerate(("waiting", "waiting", "done")):
            await c.execute(
                "INSERT INTO sort_queue(source_id, outside_id, thread_id, arrived_at, queued_at, state)"
                " VALUES ('mail-1',?,'t','','',?)",
                (f"q{n}", state),
            )
    got = await trial.spent(w.db, NOW, "America/Chicago")
    assert got.today == trial.Spell(2, 4, 2000, 200, 4.0, (("limit", 1),))
    assert got.week == trial.Spell(3, 6, 3000, 300, 7.0, (("lease", 1), ("limit", 1)))
    assert got.waiting == 2
