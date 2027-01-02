# ruff: noqa: F811
"""PIPELINE-TRUTH phase C: the review is on the work card; git completes a reviewed card only after APPROVE."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from hub.rules import hygiene
from hub.teams import approval, discipline, reviews, truth
from hub_teams.assets import hub_card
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


async def test_the_holder_reads_a_verdict_once_and_everybody_else_as_before(hub, repo, monkeypatch):
    """Item 40: the same text came twice, as the card's update in the room and as a direct message (344 of 344 in a week)."""
    from hub.delivery import admission

    team = await setup(hub, repo)
    note = "h2 branch @" + branch_with(repo, "engineer-1-w", "w")[:10]
    task = await card(hub, team, "Build W", "in_progress")
    assert (await stage(team, task, "review", note=note, reviewer=LEAD)).status_code == 200
    for who in ("e1", "e2"):  # e2 follows the room and has nothing to do with the card
        await team.call(who, "GET", "/v1/inbox?wait=0")
        async with hub.db.write() as c:
            await c.execute("UPDATE members SET notify='all' WHERE agent_id=?", (f"kg2-engineer-{who[1]}",))  # fmt: skip
    text = "reran the tests: " + "a finding, " * 60
    monkeypatch.setattr(admission, "ON", True)
    assert (await say(team, task, "lead", "CHANGES", text)).status_code == 200

    async def got(who):
        r = await team.call(who, "GET", "/v1/inbox?wait=0&limit=50")
        return [m for m in r.json()["messages"] if "CHANGES" in m["content"] + m.get("start", "")]

    room, dm = await got("e1")
    assert text.strip() in dm["content"] and dm["data"]["kind"] == "task_verdict"
    assert room["kind"] == "task_update" and room["lite"] and len(room["content"]) < 260
    assert "CHANGES: reran the tests" in room["content"] and room["id"] in room["content"]
    [other] = await got("e2")
    assert other["lite"] and other["start"].startswith("task working: CHANGES")
    # who opens the update whole and is not the holder: the text once, never again in its data
    async with hub.db.write() as c:
        await c.execute("UPDATE members SET last_read_seq=0 WHERE agent_id='kg2-engineer-2'")
    r = await team.call("e2", "GET", "/v1/inbox?wait=0&limit=50&all=true")
    whole = [m for m in r.json()["messages"] if text.strip() in m["content"]]
    assert whole and all("note" not in (m["data"] or {}) for m in whole)
    # the card keeps every word
    kept = await hub.db.fetchone("SELECT body FROM messages WHERE id=?", (room["id"],))
    assert text.strip() in kept["body"]


E2 = "kg2-engineer-2"


async def counted(team, who: str) -> int:
    return (await team.call(who, "GET", "/v1/inbox/peek")).json()["for_me"]


async def handed_in(hub, repo, reviewer: str, who: str = "e1"):
    """A card of `who` in review; everybody has then read everything."""
    team = await setup(hub, repo)
    note = "h2 branch @" + branch_with(repo, "engineer-1-w", "w")[:10]
    body = {"title": "Build W", "assignee": LEAD if who == "lead" else E1}
    task = (await team.call("lead", "POST", "/v1/teams/kg2/tasks", json=body)).json()["id"]
    assert (await stage(team, task, "in_progress", who)).status_code == 200
    assert (await stage(team, task, "review", who, note=note, reviewer=reviewer)).status_code == 200
    async with hub.db.write() as c:
        await c.execute("UPDATE members SET last_read_seq=(SELECT MAX(seq) FROM messages)")
    return team, task


async def card_line(hub, task: str) -> int:
    sql = "SELECT MAX(seq) AS s FROM messages WHERE kind='task_update' AND json_extract(data,'$.task')=?"
    return (await hub.db.fetchone(sql, (task,)))["s"]


async def test_a_verdict_that_came_twice_counts_and_rings_once(hub, repo, monkeypatch):
    """Item 40: the card's line and the direct message both counted for their reader, and both were pushed."""
    team, task = await handed_in(hub, repo, LEAD)
    pushed: list[tuple[int, list[str]]] = []
    notifier = hub.app.state.notifier
    publish = notifier.publish

    async def spy(room, seq, ids):
        pushed.append((seq, list(ids)))
        await publish(room, seq, ids)

    monkeypatch.setattr(notifier, "publish", spy)
    assert (await say(team, task, "lead", "CHANGES", "the test fails")).status_code == 200
    line = await card_line(hub, task)
    assert all(E1 not in ids for seq, ids in pushed if seq == line)  # not pushed a second time
    assert any(E1 in ids for seq, ids in pushed if seq > line)  # the direct message is
    assert await counted(team, "e1") == 1
    r = await team.call("e1", "GET", "/v1/inbox?wait=0&mentions_only=true&mark_read=false")
    assert [m["data"]["kind"] for m in r.json()["messages"]] == ["task_verdict"]
    r = await team.call("e1", "GET", "/v1/inbox?wait=0&mark_read=false")  # nothing is lost
    assert line in [m["seq"] for m in r.json()["messages"]]


@pytest.mark.parametrize("why", ["the switch is off", "no direct message went"])
async def test_the_card_line_still_counts_when(hub, repo, monkeypatch, why):
    from hub.delivery import notices
    from hub.teams import pipeline

    team, task = await handed_in(hub, repo, LEAD)
    if why == "the switch is off":
        monkeypatch.setattr(notices, "VERDICT_ONCE", False)
    else:

        async def refused(*a, **k):
            return False

        monkeypatch.setattr(pipeline, "_dm", refused)
    assert (await say(team, task, "lead", "CHANGES", "the test fails")).status_code == 200
    assert await counted(team, "e1") == (2 if why == "the switch is off" else 1)
    assert await notices.rings(hub.db, await card_line(hub, task), E1)


async def test_a_lead_who_got_no_copy_is_still_told_by_the_card_line(hub, repo):
    """Another member's verdict: only the holder gets the DM, and the line is all the lead has to merge on."""
    from hub.delivery import notices

    team, task = await handed_in(hub, repo, E2)
    assert (await say(team, task, "e2", "APPROVE")).status_code == 200
    line = await card_line(hub, task)
    assert await notices.rings(hub.db, line, LEAD)
    assert not await notices.rings(hub.db, line, E1)
    assert await counted(team, "e1") == 1


async def test_a_lead_who_holds_the_card_reads_its_verdict_once(hub, repo):
    team, task = await handed_in(hub, repo, E1, who="lead")
    assert (await say(team, task, "e1", "APPROVE")).status_code == 200
    assert await counted(team, "lead") == 1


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
    # (CARD-TRUTH B4: a verdict on a card in progress is no longer refused, see the tests at the end of this file)
    assert (await stage(team, task, "review", note=note)).status_code == 200  # same reviewer
    row = await hub.db.fetchone("SELECT * FROM card_reviews WHERE task_id=? AND sha=''", (task,))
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


async def test_a_deploy_that_names_the_card_still_waits_for_the_verdict(hub, repo, monkeypatch):
    team = await setup(hub, repo)
    task = await card(hub, team, "Named by hand", "in_progress")
    await stage(team, task, "review", reviewer=LEAD)
    other = "/somewhere/else"

    async def git_says(event: str) -> None:
        await hygiene.apply_refs(hub.db, None, event, "a" * 40, [f"ship {task}"], other)

    await git_says("deployed")
    assert await state_of(hub, task) == "review"  # pending, found by id from another repository
    assert (await say(team, task, "lead", "CHANGES")).status_code == 200
    await git_says("deployed")
    await git_says("merged")
    assert await state_of(hub, task) == "working"
    row = await hub.db.fetchone(
        "SELECT verdict FROM card_reviews WHERE task_id=? AND sha=''", (task,)
    )
    assert row["verdict"] == "CHANGES"
    await stage(team, task, "review")
    monkeypatch.setattr(truth, "ON", False)  # switched off later: the card can still be answered
    assert (await say(team, task, "lead", "APPROVE")).status_code == 200
    await git_says("deployed")
    assert await state_of(hub, task) == "completed"


async def test_a_commit_after_approve_needs_a_new_verdict(hub, repo):
    team = await setup(hub, repo)
    task = await card(hub, team, "More work", "in_progress")
    body = {"repo": str(repo), "branch": "engineer-1-more", "sha": "a" * 40, "cards": [task]}
    await team.call("e1", "POST", "/v1/pipeline/branch", json=body)
    await stage(team, task, "review", reviewer=LEAD)
    await say(team, task, "lead", "APPROVE")

    async def verdict() -> str | None:
        r = await hub.db.fetchone(
            "SELECT verdict FROM card_reviews WHERE task_id=? AND sha=''", (task,)
        )
        return r["verdict"]

    await team.call("e1", "POST", "/v1/pipeline/branch", json=body)  # the same commit replayed
    assert await verdict() == "APPROVE"
    await team.call("e1", "POST", "/v1/pipeline/branch", json={**body, "sha": "b" * 40})
    assert await verdict() is None
    asks = "SELECT COUNT(*) AS n FROM messages WHERE json_extract(data,'$.kind')='task_review'"
    before = (await hub.db.fetchone(asks))["n"]
    await stage(team, task, "review", reviewer=LEAD)  # told again: the approval is gone
    await stage(team, task, "review", reviewer=LEAD)  # asked once is asked
    assert (await hub.db.fetchone(asks))["n"] == before + 1


# PIPELINE-DERIVE step 2: a verdict is about one commit, and only the named reviewer or the owner gives it
OLD, NEW = "a" * 40, "b" * 40


async def reviewed(hub, repo, reviewer: str | None = LEAD):
    team = await setup(hub, repo)
    task = await card(hub, team, "Per commit", "in_progress")
    push = {"repo": str(repo), "branch": "engineer-1-v", "sha": OLD, "cards": [task]}
    assert (await team.call("e1", "POST", "/v1/pipeline/branch", json=push)).status_code == 200
    extra = {"reviewer": reviewer} if reviewer else {}
    assert (await stage(team, task, "review", **extra)).status_code == 200

    async def commit_again() -> None:
        r = await team.call("e1", "POST", "/v1/pipeline/branch", json={**push, "sha": NEW})
        assert r.status_code == 200, r.text

    return team, task, commit_again


async def rows(hub, task: str) -> dict[str, tuple[str | None, str | None]]:
    got = await hub.db.fetchall(
        "SELECT sha, verdict, verdict_by FROM card_reviews WHERE task_id=?", (task,)
    )
    return {r["sha"]: (r["verdict"], r["verdict_by"]) for r in got}


async def give(team, task: str, who: str, value: str, **body: Any):
    return await team.call(
        who,
        "POST",
        f"/v1/tasks/{task}/verdict",
        json={"verdict": value, "note": "reran the tests", **body},
    )


async def test_approve_of_an_old_commit_does_not_cover_the_new_tip(hub, repo):
    team, task, commit_again = await reviewed(hub, repo)
    await commit_again()
    r = await give(team, task, "lead", "APPROVE", sha=OLD[:10])
    assert r.status_code == 200 and "this verdict is about aaaaaaaaaaaa only" in r.json()["warning"]
    got = await rows(hub, task)
    assert got[OLD] == ("APPROVE", LEAD) and got[""] == (None, None)  # kept, and not the card's
    await hygiene.apply_refs(hub.db, None, "deployed", "c" * 40, [f"ship {task}"], "/elsewhere")
    assert await state_of(hub, task) == "review"  # not complete
    r = await give(team, task, "lead", "APPROVE")  # no sha: the tip
    assert r.json()["sha"] == NEW and "warning" not in r.json(), r.text
    assert (await rows(hub, task))[""] == ("APPROVE", LEAD)


async def test_changes_goes_back_to_in_progress_and_each_commit_keeps_its_verdict(hub, repo):
    team, task, commit_again = await reviewed(hub, repo)
    r = await give(team, task, "lead", "CHANGES")
    assert r.json() == {"message_id": task, "verdict": "CHANGES", "state": "working", "sha": OLD}
    assert await state_of(hub, task) == "working"
    await commit_again()
    assert (await stage(team, task, "review")).status_code == 200  # a new hand-in
    got = await rows(hub, task)
    assert got[OLD] == ("CHANGES", LEAD) and got[""] == (None, None)
    assert (await give(team, task, "lead", "APPROVE", sha=NEW)).status_code == 200
    got = await rows(hub, task)
    assert got[OLD] == ("CHANGES", LEAD) and got[NEW] == ("APPROVE", LEAD)


async def test_only_the_named_reviewer_or_the_owner_gives_a_verdict(hub, repo):
    team, task, _ = await reviewed(hub, repo, reviewer="kg2-engineer-2")
    assert (await give(team, task, "e1", "APPROVE")).status_code == 403  # the assignee
    r = await give(team, task, "lead", "APPROVE")  # the lead, but not the named reviewer
    assert r.status_code == 403 and "named reviewer" in r.text, r.text
    assert (await give(team, task, "owner", "APPROVE")).status_code == 200
    assert (await rows(hub, task))[""][0] == "APPROVE"


async def test_no_reviewer_named_means_no_verdict_but_the_owners(hub, repo):
    team, task, _ = await reviewed(hub, repo, reviewer=None)
    assert (await give(team, task, "lead", "APPROVE")).status_code == 403
    assert (await give(team, task, "owner", "APPROVE")).status_code == 200


async def test_a_commit_named_in_the_note_is_the_one_judged(hub, repo):
    team, task, commit_again = await reviewed(hub, repo)
    await commit_again()
    r = await team.call(
        "lead",
        "POST",
        f"/v1/tasks/{task}/verdict",
        json={"verdict": "APPROVE", "note": f"APPROVE x @{OLD[:9]} (off main @{NEW[:9]})"},
    )
    assert r.json()["sha"] == OLD, r.text


@pytest.mark.parametrize(
    ("text", "flag", "sent"),
    [
        ("# APPROVE eng1-x @abc1234 (off main @def5678)\nran: pytest -q => 0\n", "", "abc1234"),
        ("off main@def5678, judged eng1-x@abc1234\n", "", "abc1234"),
        ("no commit here", "fee1234", "fee1234"),
    ],
)
def test_hub_card_verdict_sends_the_commit_judged(tmp_path, monkeypatch, text, flag, sent):
    asked: list[tuple[str, dict[str, Any]]] = []

    def call(path, body, tok, timeout):
        asked.append((path, body))
        return 200, {"verdict": "APPROVE", "sha": body["sha"], "state": "review"}

    monkeypatch.setenv("HUB_TOKEN", "t-secret")
    monkeypatch.setattr(hub_card, "call", call)
    review = tmp_path / "review.md"
    review.write_text(text + "\n" + "x" * 5000 + "\nran: ruff check => 0\n")
    argv = ["verdict", "01CARD", "APPROVE", str(review)] + (["--sha", flag] if flag else [])
    assert hub_card.main(argv) == 0
    path, body = asked[0]
    assert path == "/v1/tasks/01CARD/verdict" and body["sha"] == sent
    assert "ran: ruff check => 0" in body["note"] and len(body["note"]) <= 2000


def test_hub_card_verdict_refuses_a_review_that_names_no_commit(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HUB_TOKEN", "t-secret")
    monkeypatch.setattr(hub_card, "call", lambda *a: pytest.fail("nothing is sent"))
    review = tmp_path / "review.md"
    review.write_text("looks fine, off main @abc1234")
    assert hub_card.main(["verdict", "01CARD", "APPROVE", str(review)]) == 1
    assert "which commit" in capsys.readouterr().err


# an APPROVE covers exactly the commit reviewed, also when the hub was never told about the newer one
async def approved_branch(hub, repo):
    """A bound, handed-in, approved card on a real branch: (team, card, the approved commit)."""
    team = await setup(hub, repo)
    tip = branch_with(repo, "engineer-1-a", "a")
    task = await card(hub, team, "Approved work", "in_progress")
    push = {"repo": str(repo), "branch": "engineer-1-a", "sha": tip, "cards": [task]}
    assert (await team.call("e1", "POST", "/v1/pipeline/branch", json=push)).status_code == 200
    r = await stage(team, task, "review", note=f"engineer-1-a @{tip[:10]}", reviewer=LEAD)
    assert r.status_code == 200, r.text
    assert (await give(team, task, "lead", "APPROVE", sha=tip)).status_code == 200
    assert await approval.stands(hub.db, task)
    return team, task, tip


async def deploy_names(hub, task: str) -> None:
    await hygiene.apply_refs(hub.db, None, "deployed", "c" * 40, [f"ship {task}"], "/elsewhere")


def on_branch(repo: Path, *args: str) -> None:
    git(repo, "switch", "-q", "engineer-1-a")
    git(repo, *args)
    git(repo, "switch", "-q", "main")


@pytest.mark.parametrize("followed", [False, True])
async def test_a_merge_commit_nobody_reported_is_not_covered(hub, repo, followed):
    _, task, _ = await approved_branch(hub, repo)
    branch_with(repo, "side", "unread")
    on_branch(repo, "merge", "-q", "--no-ff", "-m", "bring side in", "side")
    if followed:  # the sweep follows the tip; the approval row of the card stays APPROVE
        await truth._follow_rebases(hub.db, str(repo))
    assert not await approval.stands(hub.db, task)
    await deploy_names(hub, task)
    assert await state_of(hub, task) == "review"


async def test_a_rebase_needs_a_new_verdict_and_the_same_tree_does_not(hub, repo):
    team, task, tip = await approved_branch(hub, repo)
    on_branch(repo, "commit", "-q", "--amend", "-m", "reworded, same files")
    assert await approval.stands(hub.db, task)
    (repo / "m").write_text("main moved")
    git(repo, "add", "m")
    git(repo, "commit", "-qm", "main moves\n\ncard: none (seed)")
    on_branch(repo, "rebase", "-q", "main")
    assert not await approval.stands(hub.db, task)
    await deploy_names(hub, task)
    assert await state_of(hub, task) == "review"
    now = await approval.current_tip(hub.db, task)
    assert now != tip
    r = await give(team, task, "lead", "APPROVE", sha=now)  # the delta approve
    assert r.status_code == 200 and "warning" not in r.json(), r.text
    await deploy_names(hub, task)
    assert await state_of(hub, task) == "completed"


async def test_the_merge_gate_and_a_deleted_branch(hub, repo):
    _, task, tip = await approved_branch(hub, repo)
    merge(repo, "engineer-1-a", "Merge A")
    git(repo, "branch", "-qd", "engineer-1-a")
    assert await approval.current_tip(hub.db, task) == tip  # the last tip seen
    assert await approval.stands(hub.db, task)


@pytest.mark.parametrize(
    "text", ["APPROVE @abc1234\n## delta\nAPPROVE @def5678\n", "probe @1111111, judged @2222222"]
)
def test_hub_card_verdict_never_guesses_between_commits(tmp_path, monkeypatch, capsys, text):
    monkeypatch.setenv("HUB_TOKEN", "t-secret")
    monkeypatch.setattr(hub_card, "call", lambda *a: pytest.fail("nothing is sent"))
    review = tmp_path / "review.md"
    review.write_text(text)
    assert hub_card.main(["verdict", "01CARD", "APPROVE", str(review)]) == 1
    assert "pass --sha" in capsys.readouterr().err


async def test_what_derive_is_told_about_a_cards_review(hub, repo):
    team, task, _ = await approved_branch(hub, repo)
    assert await approval.review(hub.db, task) == (True, "APPROVE")
    assert await approval.review(hub.db, "01NOPE") == (False, None)
    on_branch(repo, "commit", "-q", "--allow-empty", "-m", "same tree")
    assert await approval.review(hub.db, task) == (True, "APPROVE")
    (repo / "z").write_text("z")
    git(repo, "switch", "-q", "engineer-1-a")
    git(repo, "add", "z")
    git(repo, "commit", "-qm", "more")
    git(repo, "switch", "-q", "main")
    assert await approval.review(hub.db, task) == (True, None)
    assert (await give(team, task, "lead", "CHANGES")).status_code == 200
    assert await approval.review(hub.db, task) == (True, "CHANGES")


async def test_no_git_runs_in_a_repository_the_hub_does_not_know(hub, repo, monkeypatch, caplog):
    _, task, tip = await approved_branch(hub, repo)
    async with hub.db.write() as c:
        await c.execute("UPDATE teams SET home_dir='/nowhere' WHERE id='kg2'")
    ran: list[tuple[str, ...]] = []
    monkeypatch.setattr(approval, "_git", lambda *a: ran.append(a) or "")
    assert not await approval.stands(hub.db, task)  # cannot be checked: not covered
    assert await approval.current_tip(hub.db, task) == tip  # the last tip it was told
    assert ran == [] and "not known to the hub" in caplog.text
    await deploy_names(hub, task)
    assert await state_of(hub, task) == "review"


async def test_a_recorded_commands_words_are_never_taken_for_the_commit_judged(
    hub, repo, monkeypatch
):
    team, task, _ = await reviewed(hub, repo)

    async def filled(db, reviewer, task_id, note):
        return "ran: zsh /tmp/8bd33136/probe.sh => 0\n" + note

    monkeypatch.setattr(reviews.evidence, "fill", filled)
    r = await give(team, task, "lead", "APPROVE")
    assert r.status_code == 200 and r.json()["sha"] != "8bd33136", r.text


async def test_the_recorded_lines_never_push_the_reviewers_findings_out(hub, repo, monkeypatch):
    team, task, _ = await reviewed(hub, repo)
    lines = "\n".join(f"ran: pytest -q tests/{'x' * 180}{i}.py => 0" for i in range(6))

    async def filled(db, reviewer, task_id, note):
        return f"{lines}\n{note}"

    monkeypatch.setattr(reviews.evidence, "fill", filled)
    finding = "x" * 1900 + " LAST FINDING"
    r = await give(team, task, "lead", "APPROVE", note=finding)
    assert r.status_code == 200, r.text
    told = await hub.db.fetchone(
        "SELECT body FROM messages WHERE json_extract(data,'$.kind')='task_verdict'"
    )
    assert "LAST FINDING" in told["body"]


# ------------------------------------------------------------------------------------------------ CARD-TRUTH B4
async def test_a_verdict_on_a_card_in_progress_is_recorded_and_puts_it_in_review(hub, repo):
    team = await setup(hub, repo)
    task = await card(hub, team, "Built but never handed in", "in_progress")
    await team.call(
        "lead", "POST", "/v1/pipeline/dispatch", json={"to": LEAD, "card_id": task, "review": True}
    )
    assert (
        await state_of(hub, task) == "review"
    )  # B4: the review request moves the card itself (see below)
    await stage(
        team, task, "in_progress", who="e1"
    )  # sent back by hand: in progress again, the reviewer still named
    assert await state_of(hub, task) == "working"
    r = await say(team, task, "lead", "APPROVE")
    assert r.status_code == 200 and r.json()["state"] == "review", (
        r.text
    )  # recorded and moved, never refused
    row = await hub.db.fetchone(
        "SELECT verdict FROM card_reviews WHERE task_id=? AND sha=''", (task,)
    )
    assert row["verdict"] == "APPROVE"
    moved = await hub.db.fetchone(
        "SELECT detail FROM audit_log WHERE target=? AND action='task.stage' ORDER BY at DESC LIMIT 1",
        (task,),
    )
    assert "moved to review by this verdict" in moved["detail"]


async def test_changes_on_a_card_in_progress_is_recorded_and_stays_there(hub, repo):
    team = await setup(hub, repo)
    task = await card(hub, team, "Still being built", "in_progress")
    await team.call(
        "lead", "POST", "/v1/pipeline/dispatch", json={"to": LEAD, "card_id": task, "review": True}
    )
    await stage(team, task, "in_progress", who="e1")
    r = await say(team, task, "lead", "CHANGES", "not like this")
    assert r.status_code == 200 and r.json()["state"] == "working"
    row = await hub.db.fetchone(
        "SELECT verdict FROM card_reviews WHERE task_id=? AND sha=''", (task,)
    )
    assert row["verdict"] == "CHANGES"


async def test_a_verdict_on_a_blocked_or_backlog_card_is_refused_with_the_reason(hub, repo):
    team = await setup(hub, repo)
    backlog = await card(hub, team, "Not started", "backlog")
    await team.call(
        "lead",
        "POST",
        "/v1/pipeline/dispatch",
        json={"to": LEAD, "card_id": backlog, "review": True},
    )
    r = await say(team, backlog, "lead", "APPROVE")
    assert r.status_code == 409 and "nothing handed in" in r.text


async def test_a_verdict_on_a_finished_card_is_recorded_without_moving_it(hub, repo):
    team = await setup(hub, repo)
    task = await card(hub, team, "Done already", "in_progress")
    await team.call(
        "lead", "POST", "/v1/pipeline/dispatch", json={"to": LEAD, "card_id": task, "review": True}
    )
    await team.call(
        "lead",
        "PUT",
        f"/v1/tasks/{task}/stage",
        json={"stage": "complete", "note": "owner closed it"},
    )
    assert await state_of(hub, task) == "completed"
    r = await say(team, task, "lead", "APPROVE", "late but true")
    assert r.status_code == 200 and r.json()["state"] == "completed", r.text
    row = await hub.db.fetchone(
        "SELECT verdict FROM card_reviews WHERE task_id=? AND sha=''", (task,)
    )
    assert row["verdict"] == "APPROVE" and await state_of(hub, task) == "completed"


def test_hub_card_changes_names_the_kind_of_mistake_and_none_is_refused(tmp_path, monkeypatch, capsys):  # fmt: skip
    asked: list[dict[str, Any]] = []

    def call(path, body, tok, timeout):
        asked.append(body)
        return 200, {"verdict": "CHANGES", "sha": body["sha"], "state": "in_progress"}

    monkeypatch.setenv("HUB_TOKEN", "t-secret")
    monkeypatch.setattr(hub_card, "call", call)
    review = tmp_path / "review.md"
    for n, text in enumerate(("MUST: it repeats\n", "MUST: x\nkind: something-else\n"), 1):
        review.write_text(text)
        assert hub_card.main(["verdict", "01CARD", "CHANGES", str(review), "--sha", "abc1234"]) == 0
        assert len(asked) == n and "alarm-repeats" in capsys.readouterr().err
    review.write_text("MUST: it repeats\n" + "x" * 5000 + "\nkind: Alarm-Repeats\n")
    assert hub_card.main(["verdict", "01CARD", "CHANGES", str(review), "--sha", "abc1234"]) == 0
    assert "kind: alarm-repeats" in asked[-1]["note"].splitlines()[:3]
    assert "no kind" not in capsys.readouterr().err


@pytest.mark.parametrize(
    "note, kind",
    [("MUST: again\nkind: alarm-repeats", "alarm-repeats"), ("MUST: again", "not-named"), ("MUST: x\nkind: my-own-word", "not-named")],
)  # fmt: skip
async def test_the_kind_of_a_changes_is_kept_on_its_audit_row(hub, repo, note, kind):
    team, task, _ = await reviewed(hub, repo)
    await give(team, task, "lead", "CHANGES", note=note)
    row = await hub.db.fetchone("SELECT detail FROM audit_log WHERE action='task.review.verdict' AND target=?", (task,))  # fmt: skip
    assert json.loads(row["detail"])["kind"] == kind
