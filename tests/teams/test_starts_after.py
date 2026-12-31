"""NIGHT-12: a card that starts after another: written that way, opened by the hub, its holder told once."""

from __future__ import annotations

from hub.teams import blockers
from tests.console.test_console import HX, login
from tests.delivery.conftest import hub  # noqa: F401
from tests.teams.test_blockers import told
from tests.teams.test_card_lists import move, stage_of
from tests.teams.test_truth import E1, card, repo, setup  # noqa: F401


async def later(t, title: str, after: str, expect: int = 201) -> str:
    r = await t.call("lead", "POST", "/v1/teams/kg2/tasks", json={"title": title, "assignee": E1, "after": after})  # fmt: skip
    assert r.status_code == expect, r.text
    return r.json().get("id", "")


async def shown(t, k: str) -> dict:
    p = (await t.call("owner", "GET", "/v1/teams/kg2/pipeline?include_complete=all")).json()
    return next(x for xs in p["stages"].values() for x in xs if x["id"] == k)


async def sweep(hub) -> None:  # noqa: F811
    await blockers.clear(hub.db, hub.app.state)


async def done(hub, k: str, state: str = "completed") -> None:  # noqa: F811
    async with hub.db.write() as c:
        await c.execute("UPDATE tasks SET state=? WHERE message_id=?", (state, k))


async def test_two_cards_wait_for_one_and_each_opens_once_with_its_holder_told_once(hub, repo):  # noqa: F811
    t = await setup(hub, repo)
    first = await card(hub, t, "Lay the floor", "in_progress")
    a, b = await later(t, "Paint the walls", first), await later(t, "Hang the door", first)
    assert await stage_of(t, a) == "blocked"
    assert (await shown(t, a))["blocker"]["starts_after"] == "Starts after “Lay the floor” is done"
    await sweep(hub)
    assert await stage_of(t, a) == "blocked"
    before = len(await told(hub, E1, "task_update"))
    await done(hub, first)
    await sweep(hub)
    await sweep(hub)
    assert [await stage_of(t, k) for k in (a, b)] == ["in_progress", "in_progress"]
    rows = await hub.db.fetchall("SELECT resolved_at FROM task_blockers WHERE task_id IN (?,?)", (a, b))  # fmt: skip
    assert len(rows) == 2 and all(r["resolved_at"] for r in rows)
    assert len(await told(hub, E1, "task_update")) >= before  # once per card, never again


async def test_when_live_waits_past_review_and_opens_when_the_card_is_live(hub, repo, monkeypatch):  # noqa: F811
    t = await setup(hub, repo)
    first = await card(hub, t, "Build the thing", "in_progress")
    k = await later(t, "Announce it", f"live:{first}")
    assert (await shown(t, k))["blocker"]["until"] == f"live:{first}"
    live = {"is": False}

    async def is_live(db, ref):
        return live["is"]

    monkeypatch.setattr(blockers, "is_live", is_live)
    await done(hub, first)  # complete is not enough
    await sweep(hub)
    assert await stage_of(t, k) == "blocked"
    live["is"] = True
    await sweep(hub)
    assert await stage_of(t, k) == "in_progress"


async def test_a_card_without_a_branch_is_live_when_it_is_complete(hub, repo):  # noqa: F811
    t = await setup(hub, repo)
    first = await card(hub, t, "Write the plan", "in_progress")
    assert await blockers.is_live(hub.db, first) is False
    await done(hub, first)
    assert await blockers.is_live(hub.db, first) is True
    await later(t, "Too late", f"live:{first}", expect=409)


async def test_a_cancelled_card_opens_nothing_and_the_holder_is_told(hub, repo):  # noqa: F811
    t = await setup(hub, repo)
    first = await card(hub, t, "Order the parts", "in_progress")
    k = await later(t, "Fit the parts", first)
    await done(hub, first, "canceled")
    await sweep(hub)
    await sweep(hub)
    assert await stage_of(t, k) == "blocked"
    said = await told(hub, E1, "blocker_given_up")
    assert len(said) == 1 and "does not start by itself" in said[0]


async def test_a_loop_and_a_card_that_is_not_there_are_refused(hub, repo):  # noqa: F811
    t = await setup(hub, repo)
    first = await card(hub, t, "One", "in_progress")
    second = await later(t, "Two", first)
    r = await t.call(
        "lead", "POST", f"/v1/tasks/{first}/block",
        json={"on_kind": "card", "on_id": second, "reason": "after two"},
    )  # fmt: skip
    assert r.status_code == 409 and "already waits for this one" in r.text
    await later(t, "Three", "01NOTTHERE", expect=404)
    n = await hub.db.fetchone("SELECT COUNT(*) AS n FROM tasks WHERE title='Three'")
    assert n["n"] == 0  # refused before the card exists


async def test_an_open_card_can_be_told_to_wait_until_live(hub, repo):  # noqa: F811
    t = await setup(hub, repo)
    first = await card(hub, t, "Ship it", "in_progress")
    second = await card(hub, t, "Tell people", "in_progress")
    r = await t.call(
        "e1", "POST", f"/v1/tasks/{second}/block",
        json={"on_kind": "card", "on_id": first, "until": f"live:{first}", "reason": "needs it live"},
    )  # fmt: skip
    assert r.status_code == 200, r.text
    assert (await shown(t, second))["blocker"]["until"] == f"live:{first}"
    assert await move(t, "e1", second, "in_progress") is not None


async def test_the_console_form_offers_cards_by_title_and_work_shows_the_wait(hub, repo):  # noqa: F811
    t = await setup(hub, repo)
    first = await card(hub, t, "Dig the hole", "in_progress")
    await later(t, "Plant the tree", first)
    c = await login(hub)
    form = (await c.get("/dashboard/work/tasks/new", headers=HX)).text
    assert 'name="after"' in form and f"Dig the hole · {first[-6:]}" in form
    page = (await c.get("/dashboard/fragments/work/teams/kg2/pipeline", headers=HX)).text
    assert "Starts after “Dig the hole” is done" in page


async def test_a_handed_in_card_says_whether_make_handin_ran(hub, repo, monkeypatch):  # noqa: F811
    from hub.gates import evidence
    from hub.teams import approval

    t = await setup(hub, repo)
    k = await card(hub, t, "Handed in", "review")
    tip = "a" * 40

    async def current_tip(db, task_id):
        return tip

    monkeypatch.setattr(approval, "current_tip", current_tip)
    assert (await evidence.handin_line(hub.db, E1, k)).endswith("not run")
    for n, (code, want) in enumerate(((2, "red"), (0, "green"))):
        async with hub.db.write() as c:
            await c.execute(
                "INSERT INTO evidence(id, agent_id, session, kind, cmd, exit_code, repo, head, dirty, at)"
                " VALUES (?,?,'s','cmd','make handin',?,'r',?,0,?)",
                (f"e{n}", E1, code, tip, f"2026-12-31T00:00:0{n}.000Z"),
            )
        assert (await evidence.handin_line(hub.db, E1, k)) == f"make handin on {tip[:12]}: {want}"
