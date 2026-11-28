# ruff: noqa: F811
"""PIPELINE-TRUTH phase C: the review is on the work card; git completes a reviewed card only after APPROVE."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from hub.teams import discipline, truth
from tests.delivery.conftest import hub  # noqa: F401
from tests.teams.test_truth import E1, branch_with, card, git, merge, repo, setup, state_of  # noqa: F401

LEAD = "kg2-lead-1"


async def stage(team, task: str, to: str, who: str = "e1", **extra):
    return await team.call(who, "PUT", f"/v1/tasks/{task}/stage", json={"stage": to, **extra})


async def say(team, task: str, who: str, verdict: str, note: str = "reran the tests"):
    return await team.call(
        who, "POST", f"/v1/tasks/{task}/verdict", json={"verdict": verdict, "note": note}
    )


async def deployed(hub, repo: Path, tmp_path: Path, monkeypatch) -> tuple[Path, str, Any]:
    """A card handed in for review, and a deployed checkout the sweep has already seen."""
    team = await setup(hub, repo)
    tip = branch_with(repo, "engineer-1-w", "w")
    deploy = tmp_path / "deploy"
    git(tmp_path, "clone", "-q", str(repo), str(deploy))
    monkeypatch.setattr(truth, "DEPLOY_DIR", deploy)
    await truth.sweep(hub.db, None)
    task = await card(hub, team, "Build W", "in_progress")
    return deploy, f"engineer-1-w @{tip[:10]}", (team, task)


async def ship(hub, repo: Path, deploy: Path) -> None:
    merge(repo, "engineer-1-w", "Merge W")
    git(deploy, "pull", "-q")
    await truth.sweep(hub.db, None)


async def test_a_reviewed_card_is_completed_only_after_approve(hub, repo, tmp_path, monkeypatch):
    deploy, note, (team, task) = await deployed(hub, repo, tmp_path, monkeypatch)
    assert (await stage(team, task, "review", note=note, reviewer=E1)).status_code == 422
    assert (await stage(team, task, "review", note=note, reviewer="nobody")).status_code == 422
    assert await state_of(hub, task) == "working"  # a refused reviewer moves nothing
    r = await stage(team, task, "review", note=note, reviewer=LEAD)
    assert r.status_code == 200, r.text
    asked = await hub.db.fetchone(
        "SELECT body FROM messages WHERE json_extract(data,'$.kind')='task_review'"
    )
    assert task in asked["body"] and "verdict" in asked["body"]
    assert task in (await discipline.brief(hub.db, LEAD))["text"]
    await ship(hub, repo, deploy)
    assert await state_of(hub, task) == "review"  # merged and deployed, not yet approved
    assert (await say(team, task, "e1", "APPROVE")).status_code == 403  # never your own
    assert (await say(team, task, "lead", "APPROVE", "  ")).status_code == 422
    r = await say(team, task, "lead", "APPROVE")
    assert r.status_code == 200 and r.json()["state"] == "review", r.text
    assert task not in (await discipline.brief(hub.db, LEAD))["text"].split("verdict")[-1]
    await truth.sweep(hub.db, None)
    assert await state_of(hub, task) == "completed"


async def test_changes_reopens_even_merged_work_and_a_new_hand_in_needs_a_new_verdict(
    hub, repo, tmp_path, monkeypatch
):
    deploy, note, (team, task) = await deployed(hub, repo, tmp_path, monkeypatch)
    await stage(team, task, "review", note=note, reviewer=LEAD)
    merge(repo, "engineer-1-w", "Merge W")
    r = await say(team, task, "lead", "changes", "the test fails on main")
    assert r.status_code == 200 and r.json()["state"] == "working", r.text
    git(deploy, "pull", "-q")
    await truth.sweep(hub.db, None)
    assert await state_of(hub, task) == "working"
    assert (await say(team, task, "lead", "APPROVE")).status_code == 409  # not in review
    assert (await stage(team, task, "review", note=note)).status_code == 200  # same reviewer
    row = await hub.db.fetchone("SELECT * FROM card_reviews WHERE task_id=?", (task,))
    assert row["reviewer_id"] == LEAD and row["verdict"] is None
    await truth.sweep(hub.db, None)
    assert await state_of(hub, task) == "review"


async def test_off_without_the_flag(hub, repo, monkeypatch):
    team = await setup(hub, repo)
    task = await card(hub, team, "Plain", "in_progress")
    monkeypatch.setattr(truth, "ON", False)
    assert (await stage(team, task, "review", reviewer=LEAD)).status_code == 404
    assert (await say(team, task, "lead", "APPROVE")).status_code == 404
    assert (await stage(team, task, "review")).status_code == 200
