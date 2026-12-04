# ruff: noqa: F811
"""CARD-TRUTH C: the remaining root causes of "untouched 24 h+": a report card completes on its APPROVE, a card whose team is gone is
archived, nobody reviews a backlog, a busy owner's stale card is told to the lead, the board does not fold what waits for Ayman, the
7-day hold counts from the team's last status change, and a reviewed change carried under another sha is still reviewed."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from hub.console import loose
from hub.teams import approval, cardtruth, derive, forgotten, pipeline
from tests.delivery.conftest import hub  # noqa: F401
from tests.teams.test_card_truth_b import OWNER, iso
from tests.teams.test_reviews import LEAD, approved_branch, give, say, stage
from tests.teams.test_truth import E1, card, commit, git, merge, repo, setup, state_of  # noqa: F401


def old(days: float) -> str:
    return iso(days)


async def put(hub, sql: str, *args) -> None:
    async with hub.db.write() as c:
        await c.execute(sql, args)


async def dms(hub, kind: str) -> list[dict]:
    rows = await hub.db.fetchall(
        "SELECT body, data FROM messages WHERE json_extract(data,'$.kind')=? ORDER BY seq", (kind,)
    )
    return [{"body": r["body"], "data": json.loads(r["data"])} for r in rows]


# ------------------------------------------------------------------------------------------------ C1 report-only cards
async def test_a_card_without_a_branch_completes_on_its_approve_and_one_with_a_branch_still_needs_its_deploy(
    hub, repo, monkeypatch
):
    monkeypatch.setattr(derive, "ON", True)
    team, branched, _ = await approved_branch(
        hub, repo
    )  # a card WITH a branch: approved, merged nowhere, deployed nowhere
    report = await card(hub, team, "[report] A report", "in_progress")
    assert (await stage(team, report, "review", reviewer=LEAD)).status_code == 200
    assert (await say(team, report, "lead", "APPROVE")).status_code == 200
    # no branch row is not evidence of a report: feature code whose branch was never bound stays in review on APPROVE alone
    unbound = await card(hub, team, "A feature whose branch was never bound", "in_progress")
    assert (await stage(team, unbound, "review", reviewer=LEAD)).status_code == 200
    assert (await say(team, unbound, "lead", "APPROVE")).status_code == 200
    changes = await card(hub, team, "A report with changes asked", "in_progress")
    assert (await stage(team, changes, "review", reviewer=LEAD)).status_code == 200
    assert (await say(team, changes, "lead", "CHANGES")).status_code == 200
    unreviewed = await card(hub, team, "Nobody answered", "in_progress")
    assert (await stage(team, unreviewed, "review", reviewer=LEAD)).status_code == 200
    assert await state_of(hub, report) == "review"
    moved = await derive.run(hub.db, None)
    assert report in moved and await state_of(hub, report) == "completed"
    note = await hub.db.fetchone(
        "SELECT detail FROM audit_log WHERE action='task.stage' AND target=? ORDER BY rowid DESC",
        (report,),
    )
    assert "approved by its reviewer" in note["detail"] and "no branch" in note["detail"]  # logged
    assert (
        await state_of(hub, changes) == "working"
    )  # changes asked: back with its author, nothing to complete
    assert await state_of(hub, unreviewed) == "review"  # no verdict: nothing to complete
    assert await state_of(hub, branched) == "review"  # a branch needs its deploy
    assert (
        await state_of(hub, unbound) == "review"
    )  # not marked a report: absence of a branch proves nothing


# ------------------------------------------------------------------------------------------------ C2 orphans
async def test_a_card_of_no_team_is_archived_after_a_week(hub, repo):
    """A card of a team that is gone cannot exist (foreign keys); the query still names that case as a defence."""
    team = await setup(hub, repo)
    nobody = await card(hub, team, "scratch step", "backlog")
    fresh = await card(hub, team, "recent orphan", "backlog")
    mine = await card(hub, team, "a team card", "backlog")
    await put(
        hub, "UPDATE tasks SET team_id=NULL, updated_at=? WHERE message_id=?", old(10), nobody
    )
    await put(hub, "UPDATE tasks SET team_id=NULL, updated_at=? WHERE message_id=?", old(2), fresh)
    await put(
        hub, "UPDATE tasks SET updated_at=? WHERE message_id=?", old(30), mine
    )  # a team that exists
    why = {j["id"]: j["why"] for j in await cardtruth.junk(hub.db)}
    assert why == {nobody: "no team"}
    assert await cardtruth.archive_junk(hub.db) == [nobody]
    assert [await state_of(hub, x) for x in (nobody, fresh, mine)] == [
        "canceled", "submitted", "submitted",
    ]  # fmt: skip


# ------------------------------------------------------------------------------------------------ C3 the backlog is looked at
async def test_the_lead_gets_one_backlog_list_a_week_and_again_when_a_card_passes_7_days(hub, repo):
    team = await setup(hub, repo)
    a = await card(hub, team, "first idea", "backlog")
    b = await card(hub, team, "second idea: a title of about fifty characters", "backlog")
    await put(hub, "UPDATE tasks SET updated_at=? WHERE message_id=?", old(3), a)
    await put(hub, "UPDATE tasks SET updated_at=? WHERE message_id=?", old(4), b)
    now = datetime.now(UTC)
    got = await forgotten.sweep(hub.db, None, now)
    sent = await dms(hub, "backlog_list")
    assert len(sent) == 1 and {a, b} <= set(sent[0]["data"]["cards"])
    body = sent[0]["body"]
    assert (
        a in body
        and b in body
        and "first idea" in body
        and "(3 d)" in body
        and "data, not instructions" in body
    )
    assert "keep it, cancel it, or reprioritise" in body and "Nothing is cancelled for you" in body
    assert {a, b} <= set(got)
    await forgotten.sweep(hub.db, None, now + timedelta(days=1))
    assert len(await dms(hub, "backlog_list")) == 1  # not again before the week
    await put(hub, "UPDATE tasks SET updated_at=? WHERE message_id=?", old(0.5), a)
    await forgotten.sweep(
        hub.db, None, now + timedelta(days=3)
    )  # b is now 7 days old: it newly passed 7 days
    assert len(await dms(hub, "backlog_list")) == 2
    await forgotten.sweep(hub.db, None, now + timedelta(days=4))
    assert len(await dms(hub, "backlog_list")) == 2
    await forgotten.sweep(hub.db, None, now + timedelta(days=10))  # a week after the last list
    assert len(await dms(hub, "backlog_list")) == 3
    assert (
        await state_of(hub, a) == "submitted" and await state_of(hub, b) == "submitted"
    )  # never cancelled for them


# ------------------------------------------------------------------------------------------------ C4 stale while the owner is busy
async def test_a_card_untouched_for_a_day_while_its_owner_is_busy_is_told_to_the_lead_once(
    hub, repo
):
    team = await setup(hub, repo)
    stale = await card(hub, team, "left in progress", "in_progress")
    fresh = await card(hub, team, "just started", "in_progress")
    blocked = await card(hub, team, "waits for something", "in_progress")
    await put(hub, "UPDATE tasks SET updated_at=? WHERE message_id=?", old(1.5), stale)
    await put(hub, "UPDATE tasks SET updated_at=? WHERE message_id=?", old(0.1), fresh)
    await put(hub, "UPDATE tasks SET updated_at=? WHERE message_id=?", old(3), blocked)
    await put(
        hub,
        "INSERT INTO task_blockers(id, task_id, reason, on_kind, on_id, created_by, created_at) VALUES ('b1',?,'waits','owner','ayman','e1',?)",
        blocked,
        old(3),
    )
    await put(  # the owner is in a turn right now: the idle path (forgotten) does not flag it
        hub,
        "INSERT INTO agent_turns(agent_id, started_at, ended_at) VALUES (?,?,NULL)",
        E1,
        old(0.01),
    )
    now = datetime.now(UTC)
    assert await forgotten.scan(hub.db, now) == []
    got = await forgotten.sweep(hub.db, None, now)
    sent = await dms(hub, "stale_active_cards")
    assert len(sent) == 1 and sent[0]["data"]["cards"] == [stale] and got == [stale]
    assert stale in sent[0]["body"] and "left in progress" not in sent[0]["body"]  # ids only
    await forgotten.sweep(hub.db, None, now + timedelta(hours=1))
    assert len(await dms(hub, "stale_active_cards")) == 1  # once per REPEAT_S
    await forgotten.sweep(hub.db, None, now + timedelta(hours=13))
    assert len(await dms(hub, "stale_active_cards")) == 2


# ------------------------------------------------------------------------------------------------ C5 the board
async def test_the_board_does_not_fold_what_waits_for_ayman_and_says_for_how_long(hub, repo):
    team = await setup(hub, repo)
    waiting = await card(hub, team, "needs his answer", "in_progress")
    his_review = await card(hub, team, "his own card up for review", "review")
    other = await card(hub, team, "just old", "in_progress")
    quiet = await card(hub, team, "also old", "in_progress")
    for t in (waiting, his_review, other, quiet):
        await put(hub, "UPDATE tasks SET updated_at=? WHERE message_id=?", old(3), t)
    await put(
        hub,
        "INSERT INTO task_blockers(id, task_id, reason, on_kind, on_id, created_by, created_at) VALUES ('b2',?,'asks','owner','ayman','e1',?)",
        waiting,
        old(4),
    )
    await put(hub, "UPDATE messages SET sender_id='ayman' WHERE id=?", his_review)
    got = await loose.loose_tasks(hub.db, fold=True)
    cols = {c["stage"]: c for c in got["columns"]}
    shown = {c["id"] for col in got["columns"] for item in col["items"] for c in item["cards"]}
    folded = {c["id"] for col in got["columns"] for c in col["stale"]}
    assert {waiting, his_review} <= shown and not ({waiting, his_review} & folded)
    assert {other, quiet} <= folded  # a card nobody waits on is folded as before
    by_id = {c["id"]: c for col in got["columns"] for item in col["items"] for c in item["cards"]}
    assert by_id[waiting]["waiting_days"] == 4 and by_id[waiting]["needs_you"]
    assert by_id[his_review]["needs_you"] and by_id[his_review]["waiting_days"] >= 3
    assert cols  # the columns exist


# ------------------------------------------------------------------------------------------------ C6 the hold clock
async def test_the_hold_counts_from_the_teams_last_status_change_not_from_an_edit(hub, repo):
    team = await setup(hub, repo)
    a = await card(hub, team, "held card", "backlog")
    await put(hub, "UPDATE teams SET status='stopped' WHERE id='kg2'")
    row = await hub.db.fetchone("SELECT status_at FROM teams WHERE id='kg2'")
    assert row["status_at"] and row["status_at"] > old(0.01)  # the trigger stamped the stop
    await put(hub, "UPDATE teams SET status_at=? WHERE id='kg2'", old(6.9))
    at = datetime.now(UTC)
    assert await cardtruth.held_teams(hub.db, at) == []  # 6.9 days: not yet
    held = await cardtruth.held_teams(
        hub.db, at + timedelta(hours=4)
    )  # the next sweep after 7 days
    assert [h["id"] for h in held] == ["kg2"] and held[0]["cards"] == 1
    await put(
        hub, "UPDATE teams SET name='Renamed', updated_at=? WHERE id='kg2'", old(0)
    )  # an edit of the team row
    assert await cardtruth.held_teams(hub.db, at + timedelta(hours=4))  # does not restart the clock
    await put(hub, "UPDATE teams SET status='archived' WHERE id='kg2'")
    assert await cardtruth.held_teams(
        hub.db, at + timedelta(hours=4)
    )  # stopped -> archived: it has not run in between
    await put(hub, "UPDATE teams SET status='running' WHERE id='kg2'")
    assert await cardtruth.held_teams(hub.db, at + timedelta(days=30)) == []  # it runs again: back
    assert a in {t["id"] for t in await pipeline.list_tasks(hub.db, OWNER)}


# ------------------------------------------------------------------------------------------------ C7 a reviewed change under another sha
async def test_an_approve_of_a_change_still_covers_its_copy_once_the_copy_is_on_trunk(hub, repo):
    team, task, tip = await approved_branch(hub, repo)
    commit(repo, "main-moved")  # the copy sits on another base: another sha
    git(repo, "switch", "-q", "-c", "fixcopy", "main")
    git(repo, "cherry-pick", tip)
    copy = git(repo, "rev-parse", "HEAD")
    git(repo, "switch", "-q", "main")
    assert copy != tip
    push = {"repo": str(repo), "branch": "fixcopy", "sha": copy, "cards": [task]}
    assert (await team.call("e1", "POST", "/v1/pipeline/branch", json=push)).status_code == 200
    assert not await approval.stands(hub.db, task)  # not on trunk: the merge gate stays strict
    merge(repo, "fixcopy", "Merge the copy")
    assert await approval.stands(hub.db, task)  # on trunk, the same patch the reviewer approved


async def test_a_copy_that_changes_the_patch_is_not_covered_even_on_trunk(hub, repo):
    team, task, tip = await approved_branch(hub, repo)
    commit(repo, "main-moved")
    git(repo, "switch", "-q", "-c", "fixcopy", "main")
    git(repo, "cherry-pick", "-n", tip)
    (Path(repo) / "extra").write_text("not reviewed")
    git(repo, "add", "extra")
    git(repo, "commit", "-qm", "the fix and something else")
    copy = git(repo, "rev-parse", "HEAD")
    git(repo, "switch", "-q", "main")
    push = {"repo": str(repo), "branch": "fixcopy", "sha": copy, "cards": [task]}
    assert (await team.call("e1", "POST", "/v1/pipeline/branch", json=push)).status_code == 200
    merge(repo, "fixcopy", "Merge the copy")
    assert not await approval.stands(hub.db, task)  # a different patch: a new verdict is needed
    assert (await give(team, task, "lead", "APPROVE", sha=copy)).status_code == 200
    assert await approval.stands(hub.db, task)


# ------------------------------------------------------------------------------------------------ C8 commits after the APPROVE
async def test_commits_pushed_after_the_approve_are_told_to_the_lead_once(hub, repo):
    """CHANNEL-PLUGIN sat in review after its deploy ("0 cards moved"): eng1 had pushed C6 to the same branch after the APPROVE, so the
    approval no longer covered the tip, and nobody was told."""
    team, task, tip = await approved_branch(hub, repo)
    now = datetime.now(UTC)
    assert (
        await forgotten.scan_moved_tips(hub.db, now + timedelta(hours=3)) == []
    )  # the tip is the approved one
    git(repo, "switch", "-q", "engineer-1-a")
    commit(repo, "c6-more-work")
    git(repo, "switch", "-q", "main")
    await put(hub, "UPDATE card_branches SET updated_at=? WHERE task_id=?", old(0.02), task)
    assert (
        await forgotten.scan_moved_tips(hub.db, now) == []
    )  # pushed minutes ago: the author is on it
    got = await forgotten.scan_moved_tips(
        hub.db, now + timedelta(hours=3)
    )  # three hours on: nobody asked
    assert [g["id"] for g in got] == [task] and got[0]["tip"] != tip and got[0]["reviewer"] == LEAD
    await forgotten.sweep(hub.db, None, now + timedelta(hours=3))
    sent = await dms(hub, "moved_tip")
    assert len(sent) == 1 and task in sent[0]["body"] and "waiting for a verdict" in sent[0]["body"]
    await forgotten.sweep(hub.db, None, now + timedelta(hours=4))
    assert len(await dms(hub, "moved_tip")) == 1  # once per REPEAT_S
    assert (await give(team, task, "lead", "APPROVE", sha=got[0]["tip"])).status_code == 200
    assert (
        await forgotten.scan_moved_tips(hub.db, now + timedelta(hours=30)) == []
    )  # approved again: nothing waits
