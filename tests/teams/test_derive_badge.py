# ruff: noqa: F811
"""PIPELINE-DERIVE step 7: each card with a branch says when it was last held against git, or that git disagrees with the board."""

from __future__ import annotations

from hub.teams import derive, truth
from tests.console.test_console import login
from tests.delivery.conftest import hub  # noqa: F401
from tests.teams.conftest import make_team
from tests.teams.test_derive import deploy, deployed, on, work  # noqa: F401
from tests.teams.test_truth import card, commit, git, merge, repo, setup, state_of  # noqa: F401


async def board(hub) -> str:
    c = await login(hub)
    r = await c.get("/dashboard/fragments/work/teams/kg2/pipeline")
    assert r.status_code == 200, r.text
    return r.text


def tile(page: str, task: str) -> str:
    return page.split(f'data-task="{task}"', 1)[1].split("</article>", 1)[0]


async def test_a_card_says_it_was_checked_and_a_hand_move_git_does_not_bear_out_is_marked(
    hub, repo, tmp_path, monkeypatch
):
    team = await setup(hub, repo)
    deployed(repo, tmp_path, monkeypatch)
    task = await card(hub, team, "Has a branch", "in_progress")
    plain = await card(hub, team, "No branch", "in_progress")
    await work(team, repo, "engineer-1-x", "x", task)
    assert "data-git" not in await board(hub)  # nothing was checked yet
    await derive.run(hub.db)
    page = await board(hub)
    assert 'data-git="ok">checked against git 1 min ago' in tile(page, task)
    assert "data-git" not in tile(page, plain)
    r = await team.call("e1", "PUT", f"/v1/tasks/{task}/stage", json={"stage": "complete"})
    assert r.status_code == 200, r.text
    await derive.run(hub.db)  # forward only: the card stays, the board says git disagrees
    assert await state_of(hub, task) == "completed"
    marked = tile(await board(hub), task)
    assert 'data-git="differs"' in marked and "git says in progress" in marked


async def test_what_is_held_on_purpose_is_not_called_a_mismatch(hub, repo, tmp_path, monkeypatch):
    team = await setup(hub, repo)
    where = deployed(repo, tmp_path, monkeypatch)
    task = await card(hub, team, "Blocked", "in_progress")
    await work(team, repo, "engineer-1-b", "b", task)
    r = await team.call(
        "e1",
        "POST",
        f"/v1/tasks/{task}/block",
        json={"on_kind": "owner", "on_id": "ayman", "reason": "wait"},
    )
    assert r.status_code == 200
    merge(repo, "engineer-1-b", "Merge B")
    deploy(repo, where)
    await derive.run(hub.db)
    snap = await derive.snapshot(hub.db)
    assert snap["checked"] == [task] and snap["mismatch"] == {}


async def test_nothing_is_recorded_during_a_deploy_and_nothing_shows_when_off(
    hub, repo, tmp_path, monkeypatch
):
    team = await setup(hub, repo)
    where = deployed(repo, tmp_path, monkeypatch)
    task = await card(hub, team, "Quiet", "in_progress")
    await work(team, repo, "engineer-1-q", "q", task)
    (where.parent / "deploy.lock").mkdir()
    await derive.run(hub.db)
    assert await derive.snapshot(hub.db) == {}
    await derive.run(hub.db, after_deploy=True)
    assert (await derive.snapshot(hub.db))["checked"] == [task]
    monkeypatch.setattr(derive, "ON", False)
    assert await derive.snapshot(hub.db) == {} and "data-git" not in await board(hub)


async def test_a_card_written_to_after_the_pass_loses_its_badge_until_the_next(hub):
    derive_on = derive.ON
    derive.ON = True
    try:
        async with hub.db.write() as c:
            await truth._put(
                c,
                derive.STATE_KEY,
                {"at": "2000-01-01T00:00:00.000Z", "checked": [], "mismatch": {}},
            )
        team = await make_team(hub)
        r = await team.call("lead", "POST", "/v1/teams/kg2/tasks", json={"title": "Moved by hand"})
        task = r.json()["id"]
        async with hub.db.write() as c:
            await truth._put(
                c, derive.STATE_KEY,
                {"at": "2000-01-01T00:00:00.000Z", "checked": [task, "quiet"], "mismatch": {task: {}, "quiet": {}}},
            )  # fmt: skip
        snap = await derive.snapshot(hub.db)
        assert snap["checked"] == ["quiet"] and list(snap["mismatch"]) == ["quiet"]
    finally:
        derive.ON = derive_on
