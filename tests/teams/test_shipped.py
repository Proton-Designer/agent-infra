# ruff: noqa: F811
"""Reviewed by shipping (hub.teams.reviews.shipped): the ship tool merged and checked a commit for the team's lead, so the deploy
completes the card; whose ship counts, what it never covers, and what the card says when it does not count."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from hub.delivery import reminders
from hub.rules import hygiene
from hub.teams import authorship, derive, forgotten, truth
from tests.at_once import at_once
from tests.delivery.conftest import hub  # noqa: F401
from tests.teams.test_binding import patch_id, send
from tests.teams.test_derive import deploy, deployed, work
from tests.teams.test_truth import card, commit, git, merge, repo, setup, state_of  # noqa: F401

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
    git(repo, "switch", "-qc", "other")
    old = commit(repo, "other")
    git(repo, "switch", "-q", "main")
    merge(repo, "other", f"Merge other\n\nfollows card {task}")
    got = await shipped(team, task, old)  # on main, and not said to be this card's
    assert not got["recorded"] and "names this card" in got["line"]
    git(repo, "switch", "-qc", "loose")
    sha = commit(repo, "y")
    git(repo, "switch", "-q", "main")
    merge(repo, "loose", f"Merge y\n\ncard: {task}")
    got = await shipped(team, task, sha)
    assert not got["recorded"] and f"never told who made {sha[:12]}" in got["line"]
    await send(team, repo, "loose", sha=sha, none=True)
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


async def on_branch(repo: Path, name: str, branch: str = "engineer-1-x") -> str:
    git(repo, "switch", "-q", branch)
    sha = commit(repo, name)
    git(repo, "switch", "-q", "main")
    return sha


@pytest.mark.parametrize("told", ["another card", "no card", "late", "never", "bound"])
async def test_a_commit_of_the_leads_is_found_whatever_the_hub_was_told_of_it(
    hub, repo, tmp_path, monkeypatch, told
):
    team, _, task, _ = await built(hub, repo, tmp_path, monkeypatch)
    sha = await on_branch(repo, "by-lead")
    if told == "another card":
        other = await card(hub, team, "Another", "in_progress")
        assert (await send(team, repo, "lead-y", "lead", sha=sha, cards=[other])).status_code == 200
    if told == "no card":
        assert (await send(team, repo, "engineer-1-x", "lead", sha=sha, none=True)).is_success
    if told == "bound":  # by its assignee, by hand: that says nothing of who made it
        body = {"op": "bind", "sha": sha, "task_id": task}
        r = await send(team, repo, "engineer-1-x", **body)
        assert r.is_success and r.json()["task_id"] == task, r.text
    tip = await work(team, repo, "engineer-1-x", "x2", task)  # and the assignee goes on
    if (
        told == "late"
    ):  # from the spool, after the newer one: the tip does not go back, who made it is kept
        assert (await send(team, repo, "engineer-1-x", "lead", sha=sha, cards=[task])).is_success
    merge(repo, "engineer-1-x", "Merge X")
    got = await shipped(team, task, tip)
    why = f"never told who made {sha[:12]}" if told in ("never", "bound") else "wrote commits of it"
    assert not got["recorded"] and why in got["line"] and E2 in got["line"]
    assert (await verdicts(hub, task))[""] == (None, None)


async def test_a_rebase_nobody_told_the_hub_about_is_still_the_assignees_work(
    hub, repo, tmp_path, monkeypatch
):
    team, _, task, _ = await built(hub, repo, tmp_path, monkeypatch)
    await work(team, repo, "engineer-1-x", "x2", task)
    commit(repo, "m")
    git(repo, "rebase", "-q", "main", "engineer-1-x")  # HEAD is detached meanwhile: no hook reports
    tip = git(repo, "rev-parse", "HEAD")
    git(repo, "switch", "-q", "main")
    merge(repo, "engineer-1-x", "Merge X")
    assert (await shipped(team, task, tip))["recorded"]


async def test_work_of_somebody_else_that_was_on_main_already_is_not_asked_about(
    hub, repo, tmp_path, monkeypatch
):
    team, _, task, _ = await built(hub, repo, tmp_path, monkeypatch)
    commit(repo, "m")  # on main, by whoever
    git(repo, "switch", "-q", "engineer-1-x")
    git(repo, "merge", "-q", "main", "-m", "main in")
    git(repo, "switch", "-q", "main")
    tip = await work(team, repo, "engineer-1-x", "x2", task)
    merge(repo, "engineer-1-x", "Merge X")
    commit(repo, "later")
    assert (await shipped(team, task, tip))["recorded"]


async def test_a_lead_of_another_team_sees_no_card_or_does_not_count(
    hub, repo, tmp_path, monkeypatch
):
    team, _, task, tip = await built(hub, repo, tmp_path, monkeypatch)
    merge(repo, "engineer-1-x", "Merge X")
    async with (
        hub.db.write() as c
    ):  # e2 leads another team; the lead is no member of this one any more
        await c.execute("UPDATE teams SET lead_agent_id=? WHERE id='kg2'", (E2,))
        await c.execute("UPDATE team_members SET removed_at='t' WHERE agent_id=?", (LEAD,))
    r = await team.call("lead", "POST", f"/v1/tasks/{task}/shipped", json={"sha": tip})
    assert r.status_code == 404
    assert await verdicts(hub, task) == {"": (None, None)}


@pytest.mark.parametrize("state", ["completed", "canceled", "submitted"])
async def test_a_finished_or_parked_card_is_not_touched(hub, repo, tmp_path, monkeypatch, state):
    team, _, task, tip = await built(hub, repo, tmp_path, monkeypatch)
    merge(repo, "engineer-1-x", "Merge X")
    async with hub.db.write() as c:
        await c.execute("UPDATE tasks SET state=? WHERE message_id=?", (state, task))
    assert not (await shipped(team, task, tip))["recorded"]
    assert await state_of(hub, task) == state
    assert await verdicts(hub, task) == {"": (None, None)}


async def test_a_card_whose_holder_is_gone_is_reviewed_by_shipping(
    hub, repo, tmp_path, monkeypatch
):
    team, where, task, tip = await built(hub, repo, tmp_path, monkeypatch)
    async with hub.db.write() as c:
        await c.execute("UPDATE tasks SET assignee_id=NULL WHERE message_id=?", (task,))
    merge(repo, "engineer-1-x", "Merge X")
    assert (await shipped(team, task, tip))["recorded"]
    deploy(repo, where)
    await derive.run(hub.db, after_deploy=True)
    assert await state_of(hub, task) == "completed"


async def test_a_ship_beside_a_new_commit_covers_only_what_went_in(
    hub, repo, tmp_path, monkeypatch
):
    team, where, task, tip = await built(hub, repo, tmp_path, monkeypatch)
    merge(repo, "engineer-1-x", "Merge X")
    new = await on_branch(repo, "x2")
    body = {"sha": new, "cards": [task], "patch_id": patch_id(repo, new)}
    await at_once(hub.db, shipped(team, task, tip), send(team, repo, "engineer-1-x", **body))
    merge(repo, "engineer-1-x", "Merge X2")
    deploy(repo, where)
    await derive.run(hub.db, after_deploy=True)
    assert await state_of(hub, task) == "review"


async def test_a_conflict_the_lead_solved_in_a_merge_is_the_leads_work(
    hub, repo, tmp_path, monkeypatch
):
    team, _, task, _ = await built(hub, repo, tmp_path, monkeypatch)
    (repo / "x").write_text("another x")
    git(repo, "add", "x")
    git(repo, "commit", "-qm", "x on main")
    git(repo, "switch", "-q", "engineer-1-x")
    git(repo, "merge", "-q", "main", "-m", "main in", "-X", "ours")
    (repo / "x").write_text("neither of the two")
    git(repo, "commit", "-qa", "--amend", "--no-edit")
    joined = git(repo, "rev-parse", "HEAD")
    git(repo, "switch", "-q", "main")
    tip = await work(team, repo, "engineer-1-x", "x2", task)
    merge(repo, "engineer-1-x", "Merge X")
    got = await shipped(team, task, tip)
    assert not got["recorded"] and f"never told who made {joined[:12]}" in got["line"]


async def test_what_no_merge_brought_is_not_reviewed_by_shipping(hub, repo, tmp_path, monkeypatch):
    team, _, task, tip = await built(hub, repo, tmp_path, monkeypatch)
    git(repo, "merge", "-q", "--ff-only", "engineer-1-x")
    got = await shipped(team, task, tip)
    assert not got["recorded"] and "no merge brought it" in got["line"]


CODE = "\n".join(f"def step_{i}(value):  # of the lead\n    return value * {i} + 7" for i in range(8)) + "\n"  # fmt: skip


async def by_lead(hub, team, repo: Path, texts: list[str], how: str = "card") -> list[str]:
    """Commits of the lead's on a branch of their own, for another card or for none."""
    git(repo, "switch", "-qc", "lead-own", "main")
    cards = {"cards": [await card(hub, team, "Lead's own", "in_progress")]} if how == "card" else {"none": True}  # fmt: skip
    out = []
    for i, text in enumerate(texts):
        (repo / f"lead{i}").write_text(text)
        git(repo, "add", ".")
        git(repo, "commit", "-qm", f"lead {i}")
        sha = git(repo, "rev-parse", "HEAD")
        r = await send(team, repo, "lead-own", "lead", sha=sha, **cards)
        assert r.is_success, r.text
        out.append(sha)
    git(repo, "switch", "-q", "main")
    return out


async def onto_the_card(team, repo: Path, task: str, who: str = "e1") -> str:
    """What stands in the tree is committed on the card's branch by its assignee, and told as theirs."""
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "work")
    sha = git(repo, "rev-parse", "HEAD")
    git(repo, "switch", "-q", "main")
    r = await send(team, repo, "engineer-1-x", who, sha=sha, cards=[task], patch_id=patch_id(repo, sha))  # fmt: skip
    assert r.is_success, r.text
    return sha


@pytest.mark.parametrize("how", ["card", "none"])
@pytest.mark.parametrize("taken", ["picked", "touched up", "squashed", "a part", "moved", "gone"])
async def test_the_leads_code_stays_the_leads_when_the_assignee_commits_it(
    hub, repo, tmp_path, monkeypatch, how, taken
):
    """The new commit is the assignee's by its id. Shipping it would be the lead approving their own code."""
    team, _, task, _ = await built(hub, repo, tmp_path, monkeypatch)
    small = taken in ("picked", "gone")  # the whole change: one line is enough
    texts = ["one line of the lead's\n"] if small else [CODE, CODE.replace("step", "leg")]
    shas = await by_lead(hub, team, repo, texts, how)
    git(repo, "switch", "-q", "engineer-1-x")
    git(repo, "cherry-pick", "-n", *shas)
    if taken == "touched up":
        (repo / "lead0").write_text(CODE.replace("step_3(value)", "third(value)"))
    if taken == "a part":
        git(repo, "reset", "-q", "--hard")
        (repo / "mine").write_text("mine\n" * 3 + "\n".join(CODE.split("\n")[4:12]) + "\n")
    if taken == "moved":
        git(repo, "mv", "-k", "lead0", "elsewhere")
        (repo / "elsewhere").write_text(CODE.replace("    ", "\t"))
    if taken == "gone":
        for sha in shas:  # told with its patch-id from another clone: the commit itself is not here
            async with hub.db.write() as c:
                await c.execute(
                    "INSERT OR REPLACE INTO card_commits(sha, patch_id, task_id, at) VALUES (?,?,?,'2026')",
                    ("e" * 40, patch_id(repo, sha), "another"),
                )
                await c.execute("UPDATE commit_agents SET sha=? WHERE sha=?", ("e" * 40, sha))
    tip = await onto_the_card(team, repo, task)
    merge(repo, "engineer-1-x", "Merge X")
    got = await shipped(team, task, tip)
    assert not got["recorded"] and f"wrote commits of it ({tip[:12]}" in got["line"], got
    assert E2 in got["line"] and (await verdicts(hub, task))[""] == (None, None)


async def test_the_assignees_own_change_comes_back_through_the_lead(
    hub, repo, tmp_path, monkeypatch
):
    """The lead carried it over from a branch of the assignee's that names no card; first is who made it."""
    team, _, task, _ = await built(hub, repo, tmp_path, monkeypatch)
    git(repo, "switch", "-qc", "trial", "main")
    (repo / "t").write_text(CODE)
    git(repo, "add", "t")
    git(repo, "commit", "-qm", "trial")
    first = git(repo, "rev-parse", "HEAD")
    assert (await send(team, repo, "trial", "e1", sha=first, none=True)).is_success
    commit(repo, "between")
    git(repo, "switch", "-qc", "lead-own", "main")
    git(repo, "cherry-pick", first)
    copy = git(repo, "rev-parse", "HEAD")
    assert (await send(team, repo, "lead-own", "lead", sha=copy, none=True)).is_success
    git(repo, "switch", "-q", "engineer-1-x")
    git(repo, "cherry-pick", copy)
    tip = git(repo, "rev-parse", "HEAD")
    git(repo, "switch", "-q", "main")
    assert (await send(team, repo, "engineer-1-x", "e1", sha=tip, cards=[task])).is_success
    merge(repo, "engineer-1-x", "Merge X")
    assert (await shipped(team, task, tip))["recorded"]


async def test_a_few_lines_that_everybody_writes_are_nobodys_copy(hub, repo, tmp_path, monkeypatch):
    team, _, task, _ = await built(hub, repo, tmp_path, monkeypatch)
    head = "from __future__ import annotations\n\nimport json\nimport re\nfrom typing import Any\n"
    await by_lead(hub, team, repo, [head + "\nLEAD = 1\n" + CODE])
    git(repo, "switch", "-q", "engineer-1-x")
    (repo / "mine").write_text(head + "\nMINE = 1\n" + CODE.replace("7", "8").replace("lead", "eng"))  # fmt: skip
    tip = await onto_the_card(team, repo, task)
    merge(repo, "engineer-1-x", "Merge X")
    assert (await shipped(team, task, tip))["recorded"]


async def test_when_git_does_not_say_it_is_no_review(hub, repo, tmp_path, monkeypatch):
    team, _, task, tip = await built(hub, repo, tmp_path, monkeypatch)
    merge(repo, "engineer-1-x", "Merge X")
    monkeypatch.setattr(authorship, "_out", lambda *a, **k: None)
    got = await shipped(team, task, tip)
    assert not got["recorded"] and "git does not say" in got["line"]


async def test_the_reviews_of_a_card_are_readable_per_commit(hub, repo, tmp_path, monkeypatch):
    """What the ship tool asks before a quick release: who said APPROVE for which commit, and what stands now."""
    team, _, task, tip = await built(hub, repo, tmp_path, monkeypatch)
    assert (await give(team, task, "e2", "APPROVE", tip)).status_code == 200
    got = (await team.call("lead", "GET", f"/v1/tasks/{task}/reviews")).json()["reviews"]
    assert {(r["sha"], r["reviewer"], r["verdict"]) for r in got} == {
        ("", E2, "APPROVE"),
        (tip, E2, "APPROVE"),
    }
    assert (await team.call("lead", "GET", f"/v1/tasks/{'0' * 26}/reviews")).status_code == 404
