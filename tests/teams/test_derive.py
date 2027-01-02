# ruff: noqa: F811
"""PIPELINE-DERIVE step 1 over real throwaway git repositories: a card's stage follows its newest branch's tip onto main and into
the deployed checkout with nobody moving it; the cases where it must not move; reopening; and the dry run."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hub.teams import derive, truth
from tests.delivery.conftest import hub  # noqa: F401
from tests.teams.test_binding import patch_id, send
from tests.teams.test_truth import card, commit, git, merge, repo, setup, state_of  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def on(hub, monkeypatch):  # after the app: starting it reads the flag
    monkeypatch.setattr(derive, "ON", True)


def deployed(repo: Path, tmp_path: Path, monkeypatch) -> Path:
    """A deployed checkout beside the repository, at what main is now."""
    where = tmp_path / "deploy"
    git(repo, "worktree", "add", "-q", "--detach", str(where), "main")
    monkeypatch.setattr(truth, "DEPLOY_DIR", where)
    return where


def deploy(repo: Path, where: Path) -> str:
    git(where, "checkout", "-q", "--detach", git(repo, "rev-parse", "main"))
    return git(where, "rev-parse", "HEAD")


async def work(team, repo: Path, branch: str, name: str, task: str, **extra) -> str:
    """A commit on `branch`, reported as the commit hook reports it."""
    git(repo, "switch", "-q", branch) if git(repo, "branch", "--list", branch) else git(
        repo, "switch", "-qc", branch
    )
    sha = commit(repo, name)
    git(repo, "switch", "-q", "main")
    r = await send(team, repo, branch, sha=sha, cards=[task], patch_id=patch_id(repo, sha), **extra)
    assert r.status_code == 200 and r.json()["task_id"] == task, r.text
    return sha


async def notes(hub, task: str) -> list[str]:
    rows = await hub.db.fetchall(
        "SELECT json_extract(data,'$.note') AS note FROM messages WHERE kind='task_update' AND sender_id='system'"
        " AND json_extract(data,'$.task')=? ORDER BY rowid",
        (task,),
    )
    return [r["note"] for r in rows]


async def test_a_card_follows_its_tip_to_main_and_the_deploy_with_nobody_moving_it(
    hub, repo, tmp_path, monkeypatch
):
    team = await setup(hub, repo)
    where = deployed(repo, tmp_path, monkeypatch)
    task = await card(hub, team, "Build X", "backlog")
    await work(team, repo, "engineer-1-x", "x", task)
    assert await state_of(hub, task) == "working"
    assert await derive.run(hub.db) == []
    merged = merge(repo, "engineer-1-x", "Merge X")  # no card named in the message
    assert await derive.run(hub.db) == [task] and await state_of(hub, task) == "review"
    live = deploy(repo, where)
    assert await derive.run(hub.db) == [task] and await state_of(hub, task) == "completed"
    assert await derive.run(hub.db) == []  # once
    said = await notes(hub, task)
    assert said[0].startswith(f"auto: merged {merged[:8]}") and said[1].startswith(
        f"auto: deployed {live[:8]}"
    )
    rows = await hub.db.fetchall(
        "SELECT json_extract(detail,'$.to') AS t, json_extract(detail,'$.by') AS how FROM audit_log"
        " WHERE action='task.stage' AND target=? AND agent_id='system' ORDER BY rowid",
        (task,),
    )
    assert [(r["t"], r["how"]) for r in rows] == [("review", "git"), ("completed", "git")]


async def test_a_branch_bound_before_its_first_commit_is_not_somebody_elses_live_work(
    hub, repo, tmp_path, monkeypatch
):
    team = await setup(hub, repo)
    deployed(repo, tmp_path, monkeypatch)  # main, and so a fresh branch's tip, is live
    task = await card(hub, team, "Not started", "in_progress")
    base = git(repo, "rev-parse", "main")
    r = await send(team, repo, "engineer-1-new", op="bind", sha=base, task_id=task)
    assert r.status_code == 200, r.text
    assert await derive.run(hub.db) == [] and await state_of(hub, task) == "working"


async def test_a_branch_rebound_to_another_card_brings_no_work_with_it(
    hub, repo, tmp_path, monkeypatch
):
    team = await setup(hub, repo)
    where = deployed(repo, tmp_path, monkeypatch)
    first = await card(hub, team, "First", "in_progress")
    tip = await work(team, repo, "engineer-1-x", "x", first)
    merge(repo, "engineer-1-x", "Merge X")
    deploy(repo, where)
    second = await card(hub, team, "Second", "in_progress")
    r = await send(team, repo, "engineer-1-x", op="bind", sha=tip, task_id=second)
    assert r.status_code == 200, r.text
    await derive.run(hub.db)
    assert await state_of(hub, second) == "working"


async def test_the_newest_branch_decides(hub, repo, tmp_path, monkeypatch):
    team = await setup(hub, repo)
    where = deployed(repo, tmp_path, monkeypatch)
    task = await card(hub, team, "Two goes", "in_progress")
    await work(team, repo, "engineer-1-a", "a", task)
    await work(team, repo, "engineer-1-b", "b", task)
    merge(repo, "engineer-1-a", "Merge A")
    deploy(repo, where)
    await derive.run(hub.db)
    assert await state_of(hub, task) == "working"  # b is not in
    merge(repo, "engineer-1-b", "Merge B")
    deploy(repo, where)
    await derive.run(hub.db)
    assert await state_of(hub, task) == "completed"


async def test_a_cherry_picked_branch_has_landed_only_when_all_of_it_has(
    hub, repo, tmp_path, monkeypatch
):
    team = await setup(hub, repo)
    where = deployed(repo, tmp_path, monkeypatch)
    task = await card(hub, team, "Picked", "in_progress")
    one = await work(team, repo, "engineer-1-p", "p1", task)
    two = await work(team, repo, "engineer-1-p", "p2", task)
    commit(repo, "other")
    git(repo, "cherry-pick", two)  # only the last one: not the card's work
    deploy(repo, where)
    await derive.run(hub.db)
    assert await state_of(hub, task) == "working"
    git(repo, "cherry-pick", one)
    deploy(repo, where)
    await derive.run(hub.db)
    assert await state_of(hub, task) == "completed"


@pytest.mark.parametrize(
    ("verdict", "asked", "ends"),
    [
        ("CHANGES", "t", "working"),
        (None, "t", "review"),
        (None, "", "review"),
        ("APPROVE", "t", "completed"),
    ],
)
async def test_a_reviewer_holds_completion(hub, repo, tmp_path, monkeypatch, verdict, asked, ends):
    team = await setup(hub, repo)
    where = deployed(repo, tmp_path, monkeypatch)
    task = await card(hub, team, "Reviewed", "in_progress")
    tip = await work(team, repo, "engineer-1-r", "r", task)
    merge(repo, "engineer-1-r", "Merge R")
    deploy(repo, where)
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO card_reviews(task_id, reviewer_id, requested_at, verdict) VALUES (?,?,?,?)",
            (task, "kg2-engineer-2", asked, verdict),
        )
        if verdict == "APPROVE":  # of exactly the commit on the branch
            await c.execute(
                "INSERT INTO card_reviews(task_id, sha, reviewer_id, requested_at, verdict) VALUES (?,?,?,?,?)",
                (task, tip, "kg2-engineer-2", asked, verdict),
            )
    await derive.run(hub.db)
    assert await state_of(hub, task) == ends


async def test_an_approve_of_an_older_tip_does_not_complete_the_newer_one(
    hub, repo, tmp_path, monkeypatch
):
    team = await setup(hub, repo)
    where = deployed(repo, tmp_path, monkeypatch)
    task = await card(hub, team, "Approved, then more", "in_progress")
    old = await work(team, repo, "engineer-1-v", "v1", task)
    async with hub.db.write() as c:
        for sha in ("", old):
            await c.execute(
                "INSERT INTO card_reviews(task_id, sha, reviewer_id, requested_at, verdict) VALUES (?,?,?,'t','APPROVE')",
                (task, sha, "kg2-engineer-2"),
            )
    await work(team, repo, "engineer-1-v", "v2", task)  # nobody looked at this one
    merge(repo, "engineer-1-v", "Merge V")
    deploy(repo, where)
    await derive.run(hub.db)
    assert await state_of(hub, task) == "review"


async def test_a_verdict_asked_for_is_review_before_any_merge(hub, repo):
    team = await setup(hub, repo)
    task = await card(hub, team, "Asked", "in_progress")
    await work(team, repo, "engineer-1-q", "q", task)
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO card_reviews(task_id, reviewer_id, requested_at) VALUES (?,?,?)",
            (task, "kg2-engineer-2", "2026-01-01T00:00:00Z"),
        )
    await derive.run(hub.db)
    assert await state_of(hub, task) == "review"


async def test_a_blocked_card_is_never_moved(hub, repo, tmp_path, monkeypatch):
    team = await setup(hub, repo)
    where = deployed(repo, tmp_path, monkeypatch)
    task = await card(hub, team, "Stuck", "in_progress")
    await work(team, repo, "engineer-1-s", "s", task)
    r = await team.call(
        "e1",
        "POST",
        f"/v1/tasks/{task}/block",
        json={"on_kind": "owner", "on_id": "ayman", "reason": "wait"},
    )
    assert r.status_code == 200, r.text
    before = await state_of(hub, task)
    merge(repo, "engineer-1-s", "Merge S")
    deploy(repo, where)
    assert await derive.run(hub.db) == [] and await state_of(hub, task) == before
    ((move, _),) = await derive.replay(hub.db)  # the dry run says why it stays
    assert (move.to, move.held) == ("completed", "blocked")


async def test_a_repository_with_no_deploy_stops_at_review_and_a_live_branch_completes(
    hub, repo, tmp_path
):
    team = await setup(hub, repo)
    task = await card(hub, team, "No deploy", "in_progress")
    await work(team, repo, "engineer-1-n", "n", task)
    merge(repo, "engineer-1-n", "Merge N")
    await derive.run(hub.db)
    assert await state_of(hub, task) == "review"
    truth.configure(True, f"{repo}:main")  # main IS what is live there
    await derive.run(hub.db)
    assert await state_of(hub, task) == "completed"


async def test_new_work_reopens_a_completed_card_and_it_completes_again(
    hub, repo, tmp_path, monkeypatch
):
    team = await setup(hub, repo)
    where = deployed(repo, tmp_path, monkeypatch)
    task = await card(hub, team, "Again", "in_progress")
    await work(team, repo, "engineer-1-one", "one", task)
    merge(repo, "engineer-1-one", "Merge one")
    deploy(repo, where)
    await derive.run(hub.db)
    assert await state_of(hub, task) == "completed"
    assert await derive.run(hub.db) == []
    await work(team, repo, "engineer-1-two", "two", task)  # the commit hook, nothing else
    assert await state_of(hub, task) == "working"
    assert (await notes(hub, task))[-1] == "auto: reopened, new work on engineer-1-two"
    merge(repo, "engineer-1-two", "Merge two")
    deploy(repo, where)
    await derive.run(hub.db)
    assert await state_of(hub, task) == "completed"


async def test_a_commit_replayed_late_does_not_move_the_tip_back(hub, repo, tmp_path, monkeypatch):
    team = await setup(hub, repo)
    where = deployed(repo, tmp_path, monkeypatch)
    task = await card(hub, team, "Spooled", "in_progress")
    one = await work(team, repo, "engineer-1-l", "l1", task)
    two = await work(team, repo, "engineer-1-l", "l2", task)
    await send(team, repo, "engineer-1-l", sha=one, cards=[task], patch_id=patch_id(repo, one))
    git(repo, "merge", "-q", "--no-ff", one, "-m", "Merge the first half")
    deploy(repo, where)
    await derive.run(hub.db)
    assert await state_of(hub, task) == "working"
    row = await hub.db.fetchone("SELECT tip FROM card_branches WHERE branch='engineer-1-l'")
    assert row["tip"] == two


async def test_a_rebased_branch_keeps_counting_and_the_sweep_is_the_backstop(
    hub, repo, tmp_path, monkeypatch
):
    team = await setup(hub, repo)
    where = deployed(repo, tmp_path, monkeypatch)
    task = await card(hub, team, "Rebased", "in_progress")
    await work(team, repo, "engineer-1-b", "b", task)
    commit(repo, "moved-on")
    git(repo, "rebase", "-q", "main", "engineer-1-b")
    git(repo, "switch", "-q", "main")
    await truth.sweep(hub.db, None)  # follows the new tip
    git(repo, "merge", "-q", "--ff-only", "engineer-1-b")
    deploy(repo, where)
    snap = await truth.sweep(hub.db, None)
    assert await state_of(hub, task) == "completed" and task in snap["moved"]


async def test_off_means_nothing_moves(hub, repo, tmp_path, monkeypatch):
    team = await setup(hub, repo)
    where = deployed(repo, tmp_path, monkeypatch)
    task = await card(hub, team, "Off", "in_progress")
    await work(team, repo, "engineer-1-o", "o", task)
    merge(repo, "engineer-1-o", "Merge O")
    deploy(repo, where)
    monkeypatch.setattr(derive, "ON", False)
    assert await derive.run(hub.db) == [] and await state_of(hub, task) == "working"


async def test_the_deploy_command_moves_cards_and_the_replay_moves_none(
    hub, repo, tmp_path, monkeypatch
):
    from hub.cli import app

    team = await setup(hub, repo)
    old = git(repo, "rev-parse", "main")
    where = deployed(repo, tmp_path, monkeypatch)
    task = await card(hub, team, "From the command", "in_progress")
    await work(team, repo, "engineer-1-c", "c", task)
    merge(repo, "engineer-1-c", "Merge C")
    new = deploy(repo, where)
    db = str(tmp_path / "hub.db")  # the hub fixture's database
    monkeypatch.setenv("HUB_PIPELINE_TRUTH", "1")
    monkeypatch.setenv("HUB_PIPELINE_DERIVE", "1")
    monkeypatch.setattr(truth, "deploy_dir_of", lambda _: where)
    run = lambda *args: CliRunner().invoke(app, list(args))  # noqa: E731
    out = await asyncio.to_thread(run, "pipeline-replay", "--db", db, "--deploy-dir", str(where))
    assert out.exit_code == 0, out.output
    assert "1 cards with a branch: 0 derived complete" in out.output and " 1 wrong" in out.output
    assert await state_of(hub, task) == "working"  # a dry run
    out = await asyncio.to_thread(
        run,
        "pipeline-refs",
        "deployed",
        "--repo",
        str(repo),
        "--range",
        f"{old}..{new}",
        "--db",
        db,
    )
    assert out.exit_code == 0 and f"1 card(s) moved {task}" in out.output, out.output
    assert await state_of(hub, task) == "completed"


async def refs(
    hub, repo: Path, tmp_path, monkeypatch, where: Path, event: str, old: str, new: str
) -> str:
    """`hub pipeline-refs`, as the git hook and prod.sh run it."""
    from hub.cli import app

    monkeypatch.setenv("HUB_PIPELINE_TRUTH", "1")
    monkeypatch.setenv("HUB_PIPELINE_DERIVE", "1")
    monkeypatch.setattr(truth, "deploy_dir_of", lambda _: where)
    args = [
        "pipeline-refs",
        event,
        "--repo",
        str(repo),
        "--range",
        f"{old}..{new}",
        "--db",
        str(tmp_path / "hub.db"),
    ]
    out = await asyncio.to_thread(lambda: CliRunner().invoke(app, args))
    assert out.exit_code == 0, out.output
    return out.output


async def test_a_merge_message_naming_the_card_does_not_move_what_derive_covers(
    hub, repo, tmp_path, monkeypatch
):
    team = await setup(hub, repo)
    where = deployed(repo, tmp_path, monkeypatch)
    old = git(repo, "rev-parse", "main")
    task = await card(hub, team, "Two branches", "in_progress")
    await work(team, repo, "engineer-1-a", "a", task)
    await work(team, repo, "engineer-1-b", "b", task)  # newest, never merged
    merged = merge(repo, "engineer-1-a", f"Merge A (card {task})")
    await refs(hub, repo, tmp_path, monkeypatch, where, "merged", old, merged)
    assert await state_of(hub, task) == "working"
    await refs(hub, repo, tmp_path, monkeypatch, where, "deployed", old, deploy(repo, where))
    assert await state_of(hub, task) == "working"
    await truth.sweep(hub.db, None)
    assert await state_of(hub, task) == "working"
    plain = await card(
        hub, team, "No branch", "in_progress"
    )  # not covered: still moved by its mention
    named = commit(repo, "direct", f"direct\n\ncard: {plain}")
    await refs(hub, repo, tmp_path, monkeypatch, where, "deployed", merged, deploy(repo, where))
    assert await state_of(hub, plain) == "completed", named


async def test_a_deploy_that_rolls_back_takes_its_completions_back(
    hub, repo, tmp_path, monkeypatch
):
    team = await setup(hub, repo)
    where = deployed(repo, tmp_path, monkeypatch)
    before = git(where, "rev-parse", "HEAD")
    task = await card(hub, team, "Rolled back", "in_progress")
    await work(team, repo, "engineer-1-r", "r", task)
    merge(repo, "engineer-1-r", "Merge R")
    lock = where.parent / "deploy.lock"
    lock.mkdir()  # prod.sh is deploying: the head has moved, the health checks have not passed
    new = deploy(repo, where)
    await truth.sweep(hub.db, None)  # the restarted hub's first sweep
    assert await state_of(hub, task) == "review"
    await derive.run(hub.db, after_deploy=True)  # prod.sh, once they passed
    assert await state_of(hub, task) == "completed"
    lock.rmdir()
    git(where, "checkout", "-q", "--detach", before)  # and now it is taken back after all
    assert await derive.run(hub.db) == [task] and await state_of(hub, task) == "review"
    assert (await notes(hub, task))[-1] == f"auto: rolled back, {before[:8]} is live"
    assert await derive.run(hub.db) == []
    git(where, "checkout", "-q", "--detach", new)
    await derive.run(hub.db)
    assert await state_of(hub, task) == "completed"
    commit(repo, "later")
    deploy(repo, where)  # a later deploy takes nothing back
    assert await derive.run(hub.db) == [] and await state_of(hub, task) == "completed"


async def test_an_amended_commit_replayed_late_does_not_stick_the_card(
    hub, repo, tmp_path, monkeypatch
):
    team = await setup(hub, repo)
    where = deployed(repo, tmp_path, monkeypatch)
    task = await card(hub, team, "Amended", "in_progress")
    git(repo, "switch", "-qc", "engineer-1-m")
    one = commit(repo, "m1")
    first = patch_id(repo, one)
    (repo / "extra").write_text("more")
    git(repo, "add", "extra")
    git(repo, "commit", "-q", "--amend", "--no-edit")
    two = git(repo, "rev-parse", "HEAD")
    git(repo, "switch", "-q", "main")
    await send(team, repo, "engineer-1-m", sha=two, cards=[task], patch_id=patch_id(repo, two))
    await send(team, repo, "engineer-1-m", sha=one, cards=[task], patch_id=first)  # the spool
    merge(repo, "engineer-1-m", "Merge M")
    deploy(repo, where)
    await derive.run(hub.db)
    assert await state_of(hub, task) == "completed"


async def test_a_wrong_binding_put_right_completes_the_right_card(hub, repo, tmp_path, monkeypatch):
    team = await setup(hub, repo)
    where = deployed(repo, tmp_path, monkeypatch)
    wrong = await card(hub, team, "Wrong", "in_progress")
    tip = await work(team, repo, "engineer-1-w", "w", wrong)
    right = await card(hub, team, "Right", "in_progress")
    r = await send(team, repo, "engineer-1-w", op="bind", sha=tip, task_id=right)
    assert r.status_code == 200, r.text
    merge(repo, "engineer-1-w", "Merge W")
    deploy(repo, where)
    await derive.run(hub.db)
    assert await state_of(hub, right) == "completed" and await state_of(hub, wrong) == "working"


async def test_a_newest_branch_the_hub_cannot_see_is_not_replaced_by_an_older_one(
    hub, repo, tmp_path, monkeypatch
):
    team = await setup(hub, repo)
    where = deployed(repo, tmp_path, monkeypatch)
    task = await card(hub, team, "Elsewhere", "in_progress")
    await work(team, repo, "engineer-1-a", "a", task)
    merge(repo, "engineer-1-a", "Merge A")
    deploy(repo, where)
    r = await send(team, tmp_path / "unknown", "engineer-1-z", sha="b" * 40, cards=[task])
    assert r.status_code == 200, r.text
    assert await derive.run(hub.db) == [] and await state_of(hub, task) == "working"


async def test_an_empty_branch_moved_onto_a_peers_work_counts_none_of_it(
    hub, repo, tmp_path, monkeypatch
):
    team = await setup(hub, repo)
    where = deployed(repo, tmp_path, monkeypatch)
    task = await card(hub, team, "Stacked", "in_progress")
    git(repo, "branch", "engineer-1-s", "main")
    base = git(repo, "rev-parse", "main")
    await send(team, repo, "engineer-1-s", op="bind", sha=base, task_id=task)
    git(repo, "switch", "-qc", "engineer-2-peer")
    commit(repo, "peer")
    git(repo, "switch", "-q", "main")
    git(repo, "branch", "-f", "engineer-1-s", "engineer-2-peer")
    await truth.sweep(hub.db, None)  # follows the new tip, which is the peer's
    merge(repo, "engineer-2-peer", "Merge the peer")
    deploy(repo, where)
    await derive.run(hub.db)
    assert await state_of(hub, task) == "working"


@pytest.mark.guard
def test_the_migration_trusts_finished_cards_and_hook_reported_commits_only():
    sql = (ROOT / "hub/db/migrations/058_card_worked.sql").read_text()
    db = sqlite3.connect(":memory:")
    db.executescript(
        "CREATE TABLE tasks (message_id TEXT, state TEXT);"
        "CREATE TABLE card_branches (branch TEXT, task_id TEXT, tip TEXT);"
        "CREATE TABLE card_commits (sha TEXT, patch_id TEXT, task_id TEXT);"
    )
    for task, state in (("done", "completed"), ("open", "working"), ("hooked", "working")):
        db.execute("INSERT INTO tasks VALUES (?,?)", (task, state))
        db.execute("INSERT INTO card_branches VALUES (?,?,?)", (task, task, f"sha-{task}"))
    db.execute("INSERT INTO card_commits VALUES ('sha-open', '', 'open')")  # `hub-card bind`
    db.execute("INSERT INTO card_commits VALUES ('sha-hooked', 'p', 'hooked')")  # the commit hook
    db.executescript(sql)
    rows = db.execute("SELECT branch FROM card_branches WHERE worked_tip=tip ORDER BY branch")
    assert [r[0] for r in rows] == ["done", "hooked"]
