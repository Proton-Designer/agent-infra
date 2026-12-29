# ruff: noqa: F811
"""Reviewed by shipping (hub.teams.reviews.shipped): the ship tool merged and checked a commit for the team's lead, so the deploy
completes the card; whose ship counts, what it never covers, and what the card says when it does not count."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from hub.delivery import reminders
from hub.rules import hygiene
from hub.teams import derive, forgotten, truth
from tests.at_once import at_once
from tests.delivery.conftest import hub  # noqa: F401
from tests.teams.test_derive import deploy, deployed, work
from tests.teams.test_truth import card, git, merge, repo, setup, state_of  # noqa: F401

LEAD, E2 = "kg2-lead-1", "kg2-engineer-2"


@pytest.fixture(autouse=True)
def on(hub, monkeypatch):  # after the app: starting it reads the flag
    monkeypatch.setattr(derive, "ON", True)


async def shipped(team, task: str, sha: str, who: str = "lead") -> dict[str, Any]:
    r = await team.call(who, "POST", f"/v1/tasks/{task}/shipped", json={"sha": sha})
    assert r.status_code == 200, r.text
    return r.json()


async def give(team, task: str, who: str, value: str, sha: str = ""):
    return await team.call(
        who, "POST", f"/v1/tasks/{task}/verdict",
        json={"verdict": value, "note": "reran the tests", "sha": sha},
    )  # fmt: skip


async def built(hub, repo: Path, tmp_path: Path, monkeypatch, reviewer: str | None = E2):
    """A card with real work on a branch, handed in; `reviewer` asked and silent; a deployed checkout from before it."""
    team = await setup(hub, repo)
    where = deployed(repo, tmp_path, monkeypatch)
    task = await card(hub, team, "Build X", "in_progress")
    tip = await work(team, repo, "engineer-1-x", "x", task)
    extra = {"reviewer": reviewer} if reviewer else {}
    r = await team.call("e1", "PUT", f"/v1/tasks/{task}/stage", json={"stage": "review", **extra})
    assert r.status_code == 200, r.text
    return team, where, task, tip


async def notes(hub, task: str) -> list[str]:
    rows = await hub.db.fetchall(
        "SELECT json_extract(detail,'$.note') AS n FROM audit_log WHERE action='task.note' AND target=? ORDER BY rowid",
        (task,),
    )
    return [r["n"] for r in rows]


async def verdicts(hub, task: str) -> dict[str, tuple[str | None, str | None]]:
    rows = await hub.db.fetchall("SELECT * FROM card_reviews WHERE task_id=?", (task,))
    return {r["sha"]: (r["verdict"], r["verdict_by"]) for r in rows}


async def test_a_leads_ship_is_the_review_and_the_deploy_completes_the_card(
    hub, repo, tmp_path, monkeypatch
):
    team, where, task, first = await built(hub, repo, tmp_path, monkeypatch)
    assert (await give(team, task, "e2", "APPROVE", first)).status_code == 200
    tip = await work(team, repo, "engineer-1-x", "x2", task)  # a last fix, read by the lead in chat
    merge(repo, "engineer-1-x", "Merge X")
    await derive.run(hub.db)
    got = await shipped(team, task, tip)
    assert got["recorded"] and got["sha"] == tip and got["line"].startswith("reviewed by shipping")
    assert await state_of(hub, task) == "review"  # on main, not live yet
    assert await verdicts(hub, task) == {
        "": ("APPROVE", LEAD), first: ("APPROVE", E2), tip: ("APPROVE", LEAD),
    }  # fmt: skip
    data = {"kind": "moved_tip", "card": task, "tip": tip[:12]}
    async with hub.db.write() as c:
        assert not await reminders.stands(c, LEAD, data)
    deploy(repo, where)
    await derive.run(hub.db, after_deploy=True)
    assert await state_of(hub, task) == "completed"
    said = await hub.db.fetchone(
        "SELECT body FROM messages WHERE kind='task_update' AND sender_id=? AND body LIKE '%reviewed by shipping%'",
        (LEAD,),
    )
    assert said is not None and tip[:12] in said["body"]
    assert not (await shipped(team, task, tip))["recorded"]  # told once more: nothing changes


@pytest.mark.parametrize("who", ["e1", "e2", "owner"])
async def test_nobody_but_the_teams_lead_reviews_by_shipping(hub, repo, tmp_path, monkeypatch, who):
    team, where, task, tip = await built(hub, repo, tmp_path, monkeypatch)
    merge(repo, "engineer-1-x", "Merge X")
    for _ in range(2):
        got = await shipped(team, task, tip, who)
        assert not got["recorded"] and "is not the team's lead" in got["line"] and E2 in got["line"]
    assert await verdicts(hub, task) == {"": (None, None)}
    assert await notes(hub, task) == [got["line"]]  # on the card, once
    deploy(repo, where)
    await derive.run(hub.db, after_deploy=True)
    assert await state_of(hub, task) == "review"


async def test_a_lead_never_reviews_their_own_work_by_shipping_it(hub, repo, tmp_path, monkeypatch):
    team, _, task, _ = await built(hub, repo, tmp_path, monkeypatch)
    git(repo, "switch", "-q", "engineer-1-x")
    (repo / "fix").write_text("by the lead")
    git(repo, "add", "fix")
    git(repo, "commit", "-qm", "fix")
    tip = git(repo, "rev-parse", "HEAD")
    git(repo, "switch", "-q", "main")
    body = {"repo": str(repo), "branch": "engineer-1-x", "sha": tip, "cards": [task]}
    assert (await team.call("lead", "POST", "/v1/pipeline/branch", json=body)).status_code == 200
    merge(repo, "engineer-1-x", "Merge X")
    got = await shipped(team, task, tip)
    assert not got["recorded"] and "wrote commits of it" in got["line"] and E2 in got["line"]
    # another commit after it, by its assignee, does not make the lead's own go away
    late = await work(team, repo, "engineer-1-x", "x3", task)
    merge(repo, "engineer-1-x", "Merge X again")
    assert "wrote commits of it" in (await shipped(team, task, late))["line"]
    async with hub.db.write() as c:
        await c.execute("UPDATE tasks SET assignee_id=? WHERE message_id=?", (LEAD, task))
    assert "own assignee" in (await shipped(team, task, late))["line"]
    assert (await verdicts(hub, task))[""] == (None, None)


async def test_a_rebase_by_the_lead_is_not_writing_the_card(hub, repo, tmp_path, monkeypatch):
    team, _, task, _ = await built(hub, repo, tmp_path, monkeypatch)
    (repo / "m").write_text("main moved")
    git(repo, "add", "m")
    git(repo, "commit", "-qm", "main moves\n\ncard: none (seed)")
    git(repo, "rebase", "-q", "main", "engineer-1-x")
    tip = git(repo, "rev-parse", "HEAD")
    git(repo, "switch", "-q", "main")
    from tests.teams.test_binding import patch_id

    body = {
        "repo": str(repo), "branch": "engineer-1-x", "sha": tip, "cards": [task],
        "patch_id": patch_id(repo, tip),
    }  # fmt: skip
    assert (await team.call("lead", "POST", "/v1/pipeline/branch", json=body)).status_code == 200
    merge(repo, "engineer-1-x", "Merge X")
    assert (await shipped(team, task, tip))["recorded"]


async def test_changes_stand_until_the_card_is_handed_in_again(hub, repo, tmp_path, monkeypatch):
    team, where, task, tip = await built(hub, repo, tmp_path, monkeypatch)
    assert (await give(team, task, "e2", "CHANGES")).status_code == 200
    merge(repo, "engineer-1-x", "Merge X")
    got = await shipped(team, task, tip)
    assert not got["recorded"] and f"{E2} asked for changes" in got["line"]
    deploy(repo, where)
    await derive.run(hub.db, after_deploy=True)
    assert await state_of(hub, task) == "working"
    assert (await verdicts(hub, task))[""] == ("CHANGES", E2)


async def test_only_the_commit_that_went_in_is_covered(hub, repo, tmp_path, monkeypatch):
    team, where, task, tip = await built(hub, repo, tmp_path, monkeypatch)
    got = await shipped(team, task, tip)  # said, and not so: nothing was merged
    assert not got["recorded"] and "does not see" in got["line"]
    merge(repo, "engineer-1-x", "Merge X")
    newer = await work(
        team, repo, "engineer-1-x", "x2", task
    )  # the tip moved on before the hub was told
    got = await shipped(team, task, tip)
    assert not got["recorded"] and f"newest commit {newer[:12]} is not in" in got["line"]
    merge(repo, "engineer-1-x", "Merge X2")
    assert (await shipped(team, task, newer))["recorded"]
    after = await work(team, repo, "engineer-1-x", "x3", task)  # and after the hub was told
    merge(repo, "engineer-1-x", "Merge X3")
    deploy(repo, where)
    await derive.run(hub.db, after_deploy=True)
    assert await state_of(hub, task) == "review"
    assert after not in await verdicts(hub, task)
    assert (
        await team.call("lead", "POST", f"/v1/tasks/{task}/shipped", json={"sha": newer[:10]})
    ).status_code == 422


async def test_a_branch_the_lead_joined_with_main_first_covers_the_cards_commit(
    hub, repo, tmp_path, monkeypatch
):
    team, _, task, tip = await built(hub, repo, tmp_path, monkeypatch)
    git(repo, "switch", "-qc", "lead-join")
    joined = merge(repo, "engineer-1-x", "join")
    git(repo, "switch", "-q", "main")
    merge(repo, "lead-join", "Merge the join")
    got = await shipped(team, task, joined)
    assert got["recorded"] and got["sha"] == tip


async def test_a_card_nobody_reviews_gets_a_note_and_no_review_to_renew(
    hub, repo, tmp_path, monkeypatch
):
    team, where, task, tip = await built(hub, repo, tmp_path, monkeypatch, reviewer=None)
    merge(repo, "engineer-1-x", "Merge X")
    assert "nobody was asked" in (await shipped(team, task, tip, "e2"))["line"]
    assert await notes(hub, task) == []
    assert (await shipped(team, task, tip))["recorded"]
    assert await verdicts(hub, task) == {}
    assert ["reviewed by shipping" in n for n in await notes(hub, task)] == [True]
    deploy(repo, where)
    await derive.run(hub.db, after_deploy=True)
    assert await state_of(hub, task) == "completed"


async def test_a_card_without_a_branch_is_completed_by_the_deploy_that_names_it(
    hub, repo, tmp_path, monkeypatch
):
    team = await setup(hub, repo)
    task = await card(hub, team, "Never bound", "in_progress")
    await team.call(
        "e1", "PUT", f"/v1/tasks/{task}/stage", json={"stage": "review", "reviewer": E2}
    )
    sha = git(repo, "rev-parse", "main")
    assert (await shipped(team, task, sha))["recorded"]
    await hygiene.apply_refs(hub.db, None, "deployed", sha, [f"ship {task}"], "/elsewhere")
    assert await state_of(hub, task) == "completed"


async def test_a_card_that_was_never_handed_in_goes_to_review_with_it(
    hub, repo, tmp_path, monkeypatch
):
    team, _, task, tip = await built(hub, repo, tmp_path, monkeypatch)
    r = await team.call("e1", "PUT", f"/v1/tasks/{task}/stage", json={"stage": "in_progress"})
    assert r.status_code == 200
    merge(repo, "engineer-1-x", "Merge X")
    assert (await shipped(team, task, tip))["recorded"]
    assert await state_of(hub, task) == "review"
    assert (await verdicts(hub, task))[""] == ("APPROVE", LEAD)


async def test_a_blocked_card_is_left_alone(hub, repo, tmp_path, monkeypatch):
    team, _, task, tip = await built(hub, repo, tmp_path, monkeypatch)
    body = {"on_kind": "agent", "on_id": E2, "reason": "a key"}
    assert (await team.call("e1", "POST", f"/v1/tasks/{task}/block", json=body)).status_code == 200
    merge(repo, "engineer-1-x", "Merge X")
    got = await shipped(team, task, tip)
    assert not got["recorded"] and "blocked" in got["line"]


async def test_main_that_is_live_itself_needs_no_later_deploy(hub, repo, tmp_path, monkeypatch):
    team, _, task, tip = await built(hub, repo, tmp_path, monkeypatch)
    monkeypatch.setattr(truth, "LIVE", {str(repo.resolve()): "main"})
    merge(repo, "engineer-1-x", "Merge X")
    await derive.run(hub.db)
    assert await state_of(hub, task) == "review"
    assert (await shipped(team, task, tip))["recorded"]
    assert await state_of(hub, task) == "completed"


async def test_a_ship_and_changes_at_the_same_moment_never_complete_the_card(
    hub, repo, tmp_path, monkeypatch
):
    team, where, task, tip = await built(hub, repo, tmp_path, monkeypatch)
    merge(repo, "engineer-1-x", "Merge X")
    await at_once(hub.db, shipped(team, task, tip), give(team, task, "e2", "CHANGES"))
    deploy(repo, where)
    await derive.run(hub.db, after_deploy=True)
    assert await state_of(hub, task) == "working"
    assert (await verdicts(hub, task))[""] == ("CHANGES", E2)


async def test_two_ships_at_the_same_moment_are_recorded_once(hub, repo, tmp_path, monkeypatch):
    team, _, task, tip = await built(hub, repo, tmp_path, monkeypatch)
    merge(repo, "engineer-1-x", "Merge X")
    got = await at_once(hub.db, shipped(team, task, tip), shipped(team, task, tip))
    assert sorted(g["recorded"] for g in got) == [False, True]


async def test_the_lead_is_not_told_to_ask_for_a_verdict_that_the_ship_gave(
    hub, repo, tmp_path, monkeypatch
):
    from datetime import UTC, datetime, timedelta

    team, _, task, first = await built(hub, repo, tmp_path, monkeypatch)
    assert (await give(team, task, "e2", "APPROVE", first)).status_code == 200
    tip = await work(team, repo, "engineer-1-x", "x2", task)
    merge(repo, "engineer-1-x", "Merge X")
    later = datetime.now(UTC) + timedelta(hours=3)
    assert [c["id"] for c in await forgotten.scan_moved_tips(hub.db, later)] == [task]
    assert (await shipped(team, task, tip))["recorded"]
    assert await forgotten.scan_moved_tips(hub.db, later) == []
