# ruff: noqa: F811
"""PIPELINE-DERIVE step 6: a parent card's stage is the sum of its children's, and nobody moves it by hand."""

from __future__ import annotations

import pytest

from hub.teams import derive, truth
from hub_teams.assets import hub_card
from tests.delivery.conftest import hub  # noqa: F401
from tests.teams.test_derive import deploy, deployed, notes, on, work  # noqa: F401
from tests.teams.test_truth import E1, card, commit, git, merge, repo, setup, state_of  # noqa: F401


async def family(hub, team, n: int = 2) -> tuple[str, list[str]]:
    parent = await card(hub, team, "The whole job", "backlog")
    kids = []
    for i in range(n):
        r = await team.call(
            "lead", "POST", "/v1/teams/kg2/tasks",
            json={"title": f"Step {i + 1}", "assignee": E1, "parent_id": parent},
        )  # fmt: skip
        assert r.status_code == 201 and r.json()["parent_id"] == parent, r.text
        kids.append(r.json()["id"])
    return parent, kids


async def move(team, task: str, stage: str, who: str = "e1"):
    return await team.call(who, "PUT", f"/v1/tasks/{task}/stage", json={"stage": stage})


async def test_a_parent_goes_where_its_children_are_and_back_when_one_is_added(hub, repo):
    team = await setup(hub, repo)
    parent, (one, two) = await family(hub, team)
    assert await state_of(hub, parent) == "submitted"
    assert (await move(team, one, "in_progress")).status_code == 200
    assert await state_of(hub, parent) == "working"
    assert (await move(team, one, "complete")).status_code == 200
    assert await state_of(hub, parent) == "working"
    for to in ("in_progress", "complete"):
        assert (await move(team, two, to)).status_code == 200
    assert await state_of(hub, parent) == "completed"
    assert (await notes(hub, parent))[-1] == "auto: all 2 child cards complete"
    r = await team.call(
        "lead",
        "POST",
        "/v1/teams/kg2/tasks",
        json={"title": "One more", "assignee": E1, "parent_id": parent},
    )
    assert r.status_code == 201
    assert await state_of(hub, parent) == "working"


async def test_a_canceled_child_does_not_hold_the_parent_open(hub, repo):
    team = await setup(hub, repo)
    parent, (one, two) = await family(hub, team)
    async with hub.db.write() as c:
        await c.execute("UPDATE tasks SET state='canceled' WHERE message_id=?", (two,))
    for to in ("in_progress", "complete"):
        assert (await move(team, one, to)).status_code == 200
    assert await state_of(hub, parent) == "completed"


async def test_nobody_moves_a_parent_by_hand_and_a_blocked_one_stays(hub, repo):
    team = await setup(hub, repo)
    parent, (one, _) = await family(hub, team)
    r = await move(team, parent, "in_progress")
    assert r.status_code == 409 and "child cards" in r.text, r.text
    assert (await move(team, parent, "complete", "lead")).status_code == 409
    from hub.auth import scopes as sc
    from hub.auth.deps import AuthContext
    from hub.delivery import tasks as dtasks
    from hub.limits import get_limits

    me = AuthContext(E1, "claude_code", "permanent", "permanent", None, sc.ALL_SCOPES, "t")
    limits = get_limits(hub.client._transport.app.state)
    for act in (
        lambda: dtasks.claim_task(
            hub.db, me, parent, limits, hub.client._transport.app.state.notifier
        ),
        lambda: dtasks.update_task(
            hub.db,
            me,
            parent,
            "completed",
            None,
            None,
            limits,
            hub.client._transport.app.state.notifier,
        ),
    ):
        with pytest.raises(Exception) as refused:  # the delivery module's own refusal type
            await act()
        assert "child cards" in str(getattr(refused.value, "detail", refused.value))
    assert not await truth.settle(hub.db, None, "ayman", parent, "close")
    r = await team.call(
        "e1",
        "POST",
        f"/v1/tasks/{parent}/block",
        json={"on_kind": "owner", "on_id": "ayman", "reason": "wait"},
    )
    assert r.status_code == 200, r.text
    before = await state_of(hub, parent)
    await move(team, one, "in_progress")
    await derive.run(hub.db)
    assert await state_of(hub, parent) == before


async def test_a_parents_own_branch_and_commit_mentions_do_not_move_it(
    hub, repo, tmp_path, monkeypatch
):
    team = await setup(hub, repo)
    where = deployed(repo, tmp_path, monkeypatch)
    parent, (one, two) = await family(hub, team)
    await work(team, repo, "engineer-1-step1", "s1", one)
    await work(
        team, repo, "engineer-1-top", "top", parent
    )  # the case that completed a multi-step card early
    merge(repo, "engineer-1-top", f"Merge top (card {parent})")
    merge(repo, "engineer-1-step1", "Merge step 1")
    old = git(repo, "rev-parse", "main~2")
    deploy(repo, where)
    from hub.rules import hygiene

    new = git(repo, "rev-parse", "main")
    reached = set(git(repo, "rev-list", new).split())
    await hygiene.apply_refs(
        hub.db, None, "deployed", new, [f"Merge top (card {parent})"], str(repo),
        fresh=set(git(repo, "rev-list", f"{old}..{new}").split()), reached=reached,
    )  # fmt: skip
    await derive.run(hub.db)
    assert await state_of(hub, one) == "completed"
    assert await state_of(hub, two) == "submitted" and await state_of(hub, parent) == "working"


async def test_cards_can_be_put_under_a_parent_one_level_only(hub, repo):
    team = await setup(hub, repo)
    parent = await card(hub, team, "Job", "backlog")
    step = await card(hub, team, "Step", "in_progress")
    other = await card(hub, team, "Other", "backlog")

    async def under(child: str, above: str | None, who: str = "lead"):
        return await team.call(who, "PUT", f"/v1/tasks/{child}/parent", json={"parent_id": above})

    assert (await under(step, parent, "e2")).status_code == 403
    r = await under(step, parent)
    assert r.status_code == 200 and r.json()["parent_id"] == parent, r.text
    assert await state_of(hub, parent) == "working"
    assert (await under(other, step)).status_code == 422  # a child takes no children
    assert (await under(parent, other)).status_code == 422  # a parent is nobody's child
    assert (await under(step, step)).status_code in (404, 422)
    assert (await under(other, "0" * 26)).status_code == 404
    r = await under(step, None)
    assert r.status_code == 200 and "parent_id" not in r.json()


async def test_off_means_a_parent_is_an_ordinary_card(hub, repo, monkeypatch):
    team = await setup(hub, repo)
    monkeypatch.setattr(derive, "ON", False)
    parent, (one, _) = await family(hub, team)
    assert (await move(team, one, "in_progress")).status_code == 200
    assert await state_of(hub, parent) == "submitted"
    assert (await move(team, parent, "in_progress")).status_code == 200


def test_hub_card_puts_a_card_under_a_parent(monkeypatch):
    sent = []
    monkeypatch.setenv("HUB_TOKEN", "t")
    monkeypatch.setattr(
        hub_card,
        "call",
        lambda path, body, tok, timeout, method=None: (
            sent.append((path, body, method)) or (200, {})
        ),
    )
    assert hub_card.main(["parent", "01CHILD", "01PARENT"]) == 0
    assert hub_card.main(["parent", "01CHILD", "none"]) == 0
    assert sent == [
        ("/v1/tasks/01CHILD/parent", {"parent_id": "01PARENT"}, "PUT"),
        ("/v1/tasks/01CHILD/parent", {"parent_id": None}, "PUT"),
    ]


async def test_only_who_may_close_a_card_may_add_a_child_to_it(hub, repo):
    team = await setup(hub, repo)
    theirs = await card(hub, team, "Engineer one's job", "in_progress")

    async def add(who: str, **body):
        return await team.call(
            who, "POST", "/v1/teams/kg2/tasks", json={"title": "Child", "parent_id": theirs, **body}
        )

    r = await add("e2", assignee="kg2-engineer-2")
    assert r.status_code == 403, r.text
    assert (await derive.parents(hub.db)) == set() and await state_of(hub, theirs) == "working"
    assert (await add("e1")).status_code == 201
    assert (await add("lead")).status_code == 201


async def test_a_parent_with_unfinished_work_of_its_own_is_not_completed_by_its_children(
    hub, repo, tmp_path, monkeypatch
):
    team = await setup(hub, repo)
    where = deployed(repo, tmp_path, monkeypatch)
    parent = await card(hub, team, "Job with its own branch", "in_progress")
    await work(team, repo, "engineer-1-own", "own", parent)
    r = await team.call(
        "lead",
        "POST",
        "/v1/teams/kg2/tasks",
        json={"title": "Step", "assignee": E1, "parent_id": parent},
    )
    step = r.json()["id"]
    for to in ("in_progress", "complete"):
        assert (await move(team, step, to)).status_code == 200
    assert await state_of(hub, parent) == "working"
    merge(repo, "engineer-1-own", "Merge own")
    deploy(repo, where)
    await derive.run(hub.db)
    assert await state_of(hub, parent) == "completed"
    other = await card(hub, team, "Job that was sent back", "in_progress")
    kid = (
        await team.call(
            "lead",
            "POST",
            "/v1/teams/kg2/tasks",
            json={"title": "Its step", "assignee": E1, "parent_id": other},
        )
    ).json()["id"]
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO card_reviews(task_id, reviewer_id, requested_at, verdict) VALUES (?,?,'t','CHANGES')",
            (other, "kg2-engineer-2"),
        )
    for to in ("in_progress", "complete"):
        assert (await move(team, kid, to)).status_code == 200
    assert await state_of(hub, other) == "working"


async def test_a_blocked_parent_is_unblocked_by_the_stage_route_too(hub, repo):
    team = await setup(hub, repo)
    parent, (one, _) = await family(hub, team)
    assert (
        await move(team, one, "in_progress")
    ).status_code == 200  # a backlog card cannot be blocked
    body = {"on_kind": "owner", "on_id": "ayman", "reason": "wait"}
    assert (
        await team.call("lead", "POST", f"/v1/tasks/{parent}/block", json=body)
    ).status_code == 200
    r = await move(team, parent, "in_progress", "lead")
    assert r.status_code == 200, r.text


async def test_a_parent_waiting_for_its_reviewer_is_in_review_until_the_verdict(hub, repo):
    team = await setup(hub, repo)
    parent, (one,) = await family(hub, team, 1)
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO card_reviews(task_id, reviewer_id, requested_at) VALUES (?,?,'t')",
            (parent, "kg2-engineer-2"),
        )
    for to in ("in_progress", "complete"):
        assert (await move(team, one, to)).status_code == 200
    assert await state_of(hub, parent) == "review"
    async with hub.db.write() as c:
        await c.execute("UPDATE card_reviews SET verdict='APPROVE' WHERE task_id=?", (parent,))
    await derive.rollup(hub.db)
    assert await state_of(hub, parent) == "completed"


async def test_while_a_deploy_is_checked_a_parent_with_its_own_branch_is_left_alone(
    hub, repo, tmp_path, monkeypatch
):
    team = await setup(hub, repo)
    parent, (one,) = await family(hub, team, 1)
    for to in ("in_progress", "complete"):
        assert (await move(team, one, to)).status_code == 200
    before = await state_of(hub, parent)

    async def own(db, card_id, after_deploy):
        return None  # what _own_unfinished says while the live commit is not known

    monkeypatch.setattr(derive, "_own_unfinished", own)
    assert await derive.rollup(hub.db) == [] and await state_of(hub, parent) == before


async def test_the_deploy_lock_makes_the_live_commit_unknown_for_a_parents_own_branch(
    hub, repo, tmp_path, monkeypatch
):
    team = await setup(hub, repo)
    parent, _ = await family(hub, team, 1)
    deploy_dir = tmp_path / "prod" / "deploy"
    deploy_dir.mkdir(parents=True)
    monkeypatch.setattr(truth, "DEPLOY_DIR", deploy_dir)
    tip = commit(repo, "own")
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO card_branches(repo, branch, task_id, agent_id, tip, updated_at, worked_tip)"
            " VALUES (?,?,?,?,?,'t',?)",
            (str(repo.resolve()), "own", parent, E1, tip, tip),
        )
    (deploy_dir.parent / "deploy.lock").touch()
    assert await derive._own_unfinished(hub.db, parent, False) is None  # noqa: SLF001
    assert await derive._own_unfinished(hub.db, parent, True) == ("", "")  # noqa: SLF001


async def test_a_request_left_over_on_a_finished_parent_does_not_send_it_back(hub, repo):
    team = await setup(hub, repo)
    parent, (one,) = await family(hub, team, 1)
    for to in ("in_progress", "complete"):
        assert (await move(team, one, to)).status_code == 200
    assert await state_of(hub, parent) == "completed"
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO card_reviews(task_id, reviewer_id, requested_at) VALUES (?,?,'t')",
            (parent, "kg2-engineer-2"),
        )
    await derive.run(hub.db)
    assert await state_of(hub, parent) == "completed"


async def test_a_card_given_back_by_a_silent_cloud_session_parks_its_parent_with_the_rest(
    hub, repo
):
    from datetime import UTC, datetime, timedelta

    from hub.teams import cloud

    team = await setup(hub, repo)
    parent, (one, two) = await family(hub, team)
    assert (await move(team, one, "in_progress")).status_code == 200
    assert (await move(team, two, "in_progress")).status_code == 200
    r = await team.call(
        "e1", "PUT", f"/v1/tasks/{two}/stage", json={"stage": "backlog", "note": "after the fair"}
    )
    assert r.status_code == 200, r.text  # put aside until a date
    assert await hub.db.fetchone(
        "SELECT 1 FROM task_blockers WHERE task_id=? AND resolved_at IS NULL", (two,)
    )
    assert await state_of(hub, parent) == "working"
    now = datetime.now(UTC)
    await cloud.record_start(hub.db, E1, {}, now, one)
    assert await cloud.sweep(hub.db, hub.app.state.notifier, now) == []
    late = now + timedelta(seconds=cloud.SILENT_S + 60)
    assert await cloud.sweep(hub.db, hub.app.state.notifier, late) == [one]
    assert [await state_of(hub, x) for x in (one, parent)] == ["submitted", "submitted"]
    assert await cloud.sweep(hub.db, hub.app.state.notifier, late) == []
