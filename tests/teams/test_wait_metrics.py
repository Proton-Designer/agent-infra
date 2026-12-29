# ruff: noqa: F811
"""HUB-WAIT-METRICS: working vs waiting per team and day, no hub-made cards that can never complete, forgotten cards told to the lead."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from hub.teams import coverage, forgotten, waitmetrics
from tests.delivery.conftest import hub  # noqa: F401
from tests.teams.test_derive import deployed, on  # noqa: F401
from tests.teams.test_derive_coverage import (
    switched_on_long_ago,
    tmp_path_is_a_real_folder,  # noqa: F401
    unlinked_cards,
)
from tests.teams.test_truth import E1, card, commit, repo, setup  # noqa: F401

DAY = datetime(2026, 12, 1, tzinfo=UTC)


def iso(h: float) -> str:
    return (DAY + timedelta(hours=h)).isoformat(timespec="milliseconds").replace("+00:00", "Z")


async def turn(hub, who: str, a: float, b: float | None) -> None:
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO agent_turns(agent_id, started_at, ended_at) VALUES (?,?,?)",
            (who, iso(a), iso(b) if b is not None else None),
        )


async def made_at(hub, task: str, h: float) -> None:
    async with hub.db.write() as c:
        await c.execute("UPDATE messages SET created_at=? WHERE id=?", (iso(h), task))


async def staged(hub, task: str, to: str, h: float) -> None:
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO audit_log(id, at, agent_id, action, target, detail) VALUES (?,?,?,?,?,?)",
            (f"a{task}{to}{h}", iso(h), "system", "task.stage", task, json.dumps({"to": to})),
        )


async def test_a_day_is_working_hours_plus_waiting_hours_plus_features_live(hub, repo, tmp_path):
    team = await setup(hub, repo)
    open_card = await card(hub, team, "open", "backlog")
    await made_at(hub, open_card, 1.0)  # open from 01:00, nothing closes it: until "now"
    done = await card(hub, team, "done", "backlog")
    await made_at(hub, done, 1.0)
    await staged(hub, done, "completed", 10.0)  # a feature live at 10:00, closes that card at 10:00
    await turn(hub, E1, 2.0, 3.0)
    await turn(hub, E1, 5.0, 5.5)
    waits = tmp_path / "waits.jsonl"
    waits.write_text(
        json.dumps(
            {
                "who": E1,
                "queued": (DAY + timedelta(hours=3)).timestamp(),
                "started": (DAY + timedelta(hours=4)).timestamp(),
            }
        )
        + "\n"
        + json.dumps(
            {
                "who": "someone-else",
                "queued": (DAY + timedelta(hours=3)).timestamp(),
                "started": (DAY + timedelta(hours=9)).timestamp(),
            }
        )
        + "\n"
        + "not json\n"
    )
    m = await waitmetrics.team_day(hub.db, "kg2", DAY, now=DAY + timedelta(hours=12), waits=waits)
    # E1: has work 01:00-12:00 (open card), 1.5 h in turns => waits 9.5 h, of which 1 h queued for a job
    assert (m["working_h"], m["waiting_h"], m["queued_h"], m["live"]) == (1.5, 9.5, 1.0, 1), m
    assert m["agents"][E1] == {"working_h": 1.5, "waiting_h": 9.5, "queued_h": 1.0}


async def test_an_agent_with_no_open_card_is_not_waiting_and_an_open_turn_counts_until_now(
    hub, repo
):
    team = await setup(hub, repo)
    only = await card(hub, team, "closed early", "backlog")
    await made_at(hub, only, 1.0)
    await staged(hub, only, "review", 2.0)  # open 01:00-02:00 only
    await turn(hub, E1, 1.0, 2.0)
    await turn(hub, E1, 11.0, None)  # still in a turn at "now" (12:00)
    m = await waitmetrics.team_day(hub.db, "kg2", DAY, now=DAY + timedelta(hours=12))
    assert (m["working_h"], m["waiting_h"]) == (2.0, 0.0), m
    assert "working" in waitmetrics.line(m) and "waiting" in waitmetrics.line(m)


async def test_the_team_stats_and_the_briefing_carry_the_numbers(hub, repo, tmp_path, monkeypatch):
    from hub.delivery import digest

    team = await setup(hub, repo)
    monkeypatch.setenv("AGENT_JOBS_DIR", str(tmp_path))  # no waits file here: queued 0
    open_card = await card(hub, team, "open", "backlog")
    now = datetime.now(UTC)
    yesterday = (now - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE messages SET created_at=? WHERE id=?",
            (yesterday.isoformat().replace("+00:00", "Z"), open_card),
        )
        await c.execute(
            "INSERT INTO agent_turns(agent_id, started_at, ended_at) VALUES (?,?,?)",
            (
                E1,
                (yesterday + timedelta(hours=2)).isoformat(),
                (yesterday + timedelta(hours=3)).isoformat(),
            ),
        )
    r = await team.call("owner", "GET", "/v1/teams/kg2/stats")
    assert r.status_code == 200, r.text
    today = r.json()["today"]
    assert set(today) >= {"day", "working_h", "waiting_h", "queued_h", "live"}
    assert today["day"] == now.strftime("%Y-%m-%d")
    text = (await digest.build(hub.db, at=now))["text"]
    assert (
        "time Knowledge Graph 2.0:" in text and "working 1.0 h" in text and "waiting 23.0 h" in text
    ), text
    tpl = (
        Path(waitmetrics.__file__).parents[1] / "dashboard/templates/console/teams/_stats.html"
    ).read_text()
    assert "st.today.working_h" in tpl and "st.today.waiting_h" in tpl  # the team card shows them


async def test_no_card_is_made_for_a_commit_in_a_repository_where_nothing_is_live(hub, repo):
    await setup(hub, repo)
    await switched_on_long_ago(hub)
    commit(repo, "x", "work with no card and no deploy anywhere")
    await __import__("hub.teams.truth", fromlist=["sweep"]).sweep(hub.db, None)
    assert await unlinked_cards(hub) == []  # it would sit in review for ever (ULM: 125 of them)


async def test_a_card_is_still_made_when_something_is_live_and_old_dead_ones_are_archived_not_deleted(
    hub, repo, tmp_path, monkeypatch
):
    from hub.teams import truth

    await setup(hub, repo)
    await switched_on_long_ago(hub)
    where = deployed(repo, tmp_path, monkeypatch)
    commit(repo, "y", "work while something is live")
    await truth.sweep(hub.db, None)
    (made,) = await unlinked_cards(hub)
    assert made["state"] in ("review", "completed")
    # a dead one: bound to an unlinked-<sha> branch, in review, in a repository with nothing live (as ULM's were)
    async with hub.db.write() as c:
        await c.execute("UPDATE tasks SET state='review' WHERE message_id=?", (made["id"],))
    monkeypatch.setattr(truth, "DEPLOY_DIR", tmp_path / "no-deploy-any-more")
    assert await coverage.archive_dead(hub.db) == []  # nothing live on ONE sweep is not enough
    assert (await coverage.archive_dead(hub.db)) == [made["id"]]  # the second in a row archives it
    row = await hub.db.fetchone("SELECT state FROM tasks WHERE message_id=?", (made["id"],))
    assert row["state"] == "canceled"  # archived, still there
    assert await hub.db.fetchone(
        "SELECT 1 FROM audit_log WHERE target=? AND detail LIKE '%archive%'", (made["id"],)
    )
    assert await coverage.archive_dead(hub.db) == []  # once
    assert where.exists()


async def test_an_unlinked_card_in_a_repository_with_something_live_is_left_alone(
    hub, repo, tmp_path, monkeypatch
):
    from hub.teams import truth

    await setup(hub, repo)
    await switched_on_long_ago(hub)
    deployed(repo, tmp_path, monkeypatch)
    commit(repo, "z", "live repo work")
    await truth.sweep(hub.db, None)
    (made,) = await unlinked_cards(hub)
    async with hub.db.write() as c:
        await c.execute("UPDATE tasks SET state='review' WHERE message_id=?", (made["id"],))
    assert await coverage.archive_dead(hub.db) == []
    assert (await hub.db.fetchone("SELECT state FROM tasks WHERE message_id=?", (made["id"],)))[
        "state"
    ] == "review"


async def lead_dms(hub) -> list[str]:
    rows = await hub.db.fetchall(
        "SELECT body FROM messages WHERE kind='system' AND sender_id='system' AND body LIKE 'Forgotten card%'"
    )
    return [r["body"] for r in rows]


async def working_card(hub, team) -> str:
    task = await card(hub, team, "forgotten one", "backlog")
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE tasks SET state='working', assignee_id=? WHERE message_id=?", (E1, task)
        )
    return task


async def test_a_working_card_nobody_touches_while_its_assignee_is_idle_is_told_to_the_lead_once(
    hub, repo
):
    team = await setup(hub, repo)
    await working_card(hub, team)
    later = datetime.now(UTC) + timedelta(hours=6)
    flagged = await forgotten.sweep(hub.db, None, later)
    assert len(flagged) == 1
    (said,) = await lead_dms(hub)
    assert E1 in said and "idle" in said and "forgotten one" not in said  # ids only, never a title
    assert await forgotten.sweep(hub.db, None, later + timedelta(hours=1)) == []  # once
    assert (
        len(await forgotten.sweep(hub.db, None, later + timedelta(seconds=forgotten.REPEAT_S + 60)))
        == 1
    )  # again after REPEAT_S


async def test_not_flagged_when_the_assignee_is_in_a_turn_blocked_or_it_is_recent(hub, repo):
    team = await setup(hub, repo)
    task = await working_card(hub, team)
    later = datetime.now(UTC) + timedelta(hours=6)
    now = datetime.now(UTC)
    assert await forgotten.sweep(hub.db, None, now + timedelta(hours=1)) == []  # not yet 3 h
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO agent_turns(agent_id, started_at) VALUES (?,?)", (E1, now.isoformat())
        )
    assert await forgotten.sweep(hub.db, None, later) == []  # in a turn: working on something
    async with hub.db.write() as c:
        await c.execute("UPDATE agent_turns SET ended_at=? WHERE agent_id=?", (now.isoformat(), E1))
        await c.execute("UPDATE tasks SET assignee_id='kg2-lead-1' WHERE message_id=?", (task,))
    flagged = await forgotten.sweep(
        hub.db, None, later
    )  # CARD-TRUTH B7: the lead's OWN forgotten card is told to the lead too
    assert flagged == [task]
    assert any("yours" in said and task in said for said in await lead_dms(hub))


async def hub_card_in_review(hub, repo, tmp_path, monkeypatch):
    from hub.teams import truth

    await setup(hub, repo)
    await switched_on_long_ago(hub)
    deployed(repo, tmp_path, monkeypatch)
    commit(repo, "w", "hub card source")
    await truth.sweep(hub.db, None)
    (made,) = await unlinked_cards(hub)
    async with hub.db.write() as c:
        await c.execute("UPDATE tasks SET state='review' WHERE message_id=?", (made["id"],))
    return made["id"]


async def test_a_card_an_agent_made_is_never_archived_whatever_its_branch_is_called(
    hub, repo, tmp_path, monkeypatch
):
    from hub.teams import truth

    team = await setup(hub, repo)
    await switched_on_long_ago(hub)
    mine = await card(
        hub, team, "an agent's own card", "backlog"
    )  # made by the lead, not by the hub
    async with hub.db.write() as c:
        await c.execute("UPDATE tasks SET state='review' WHERE message_id=?", (mine,))
        await c.execute(
            "INSERT INTO card_branches(repo, branch, task_id, agent_id, tip, updated_at, worked_tip) VALUES (?,?,?,?,?,?,?)",
            (str(repo), "unlinked-looks-hub-made", mine, E1, "abc", "2026-12-01T00:00:00Z", "abc"),
        )
    monkeypatch.setattr(truth, "DEPLOY_DIR", tmp_path / "nothing-live")
    for _ in range(3):
        assert await coverage.archive_dead(hub.db) == []
    assert (await hub.db.fetchone("SELECT state FROM tasks WHERE message_id=?", (mine,)))[
        "state"
    ] == "review"


async def test_a_git_that_does_not_answer_or_a_single_dead_sweep_never_archives_a_card_in_a_live_repository(
    hub, repo, tmp_path, monkeypatch
):
    from hub.teams import derive, truth

    task = await hub_card_in_review(hub, repo, tmp_path, monkeypatch)
    real = derive.heads

    async def silent(_repo, after_deploy=False):
        return None  # git did not answer

    monkeypatch.setattr(derive, "heads", silent)
    for _ in range(4):
        assert await coverage.archive_dead(hub.db) == []  # unknown is not dead, however often
    monkeypatch.setattr(derive, "heads", real)
    assert await coverage.archive_dead(hub.db) == []  # live again: the count is at zero
    live = truth.DEPLOY_DIR
    monkeypatch.setattr(
        truth, "DEPLOY_DIR", tmp_path / "gone"
    )  # one sweep with nothing live (a deploy being checked) ...
    assert await coverage.archive_dead(hub.db) == []
    monkeypatch.setattr(truth, "DEPLOY_DIR", live)  # ... then live again: the count starts over
    assert await coverage.archive_dead(hub.db) == []
    monkeypatch.setattr(truth, "DEPLOY_DIR", tmp_path / "gone")
    assert await coverage.archive_dead(hub.db) == []
    assert (await hub.db.fetchone("SELECT state FROM tasks WHERE message_id=?", (task,)))[
        "state"
    ] == "review"
    assert await coverage.archive_dead(hub.db) == [task]  # two dead sweeps in a row, git answering


def test_a_history_line_that_cannot_be_written_never_fails_a_job(monkeypatch, tmp_path):
    from hub_teams import jobs

    monkeypatch.setenv("AGENT_JOBS_DIR", str(tmp_path / "not" / "a" / "dir"))
    monkeypatch.setattr(jobs, "state_dir", lambda: (_ for _ in ()).throw(ValueError("odd")))
    jobs._history(
        {"who": "x", "lane": "test"}, 1.0, 2.0, 3.0, 0, True
    )  # no exception, whatever it is


# ------------------------------------------------------------------------------------------------ CARD-TRUTH B7
async def review_card(hub, team, reviewer: str | None = "kg2-lead-1") -> str:
    task = await card(hub, team, "needs a verdict", "review")
    if reviewer:
        async with hub.db.write() as c:
            await c.execute("INSERT INTO card_reviews(task_id, reviewer_id, requested_at) VALUES (?,?,?)", (task, reviewer, "2026-12-01T00:00:00.000Z"))  # fmt: skip
    return task


async def review_dms(hub) -> list[str]:
    rows = await hub.db.fetchall(
        "SELECT body FROM messages WHERE kind='system' AND sender_id='system' AND body LIKE 'Review waiting%'"
    )
    return [r["body"] for r in rows]


async def test_a_card_in_review_with_no_verdict_for_a_day_is_told_to_the_lead_once_per_12_hours(
    hub, repo
):
    team = await setup(hub, repo)
    task = await review_card(hub, team)
    now = datetime.now(UTC)
    assert await forgotten.sweep(hub.db, None, now + timedelta(hours=23)) == []  # not yet 24 h
    later = now + timedelta(hours=25)
    assert await forgotten.sweep(hub.db, None, later) == [task]
    (said,) = await review_dms(hub)
    assert (
        task in said and "kg2-lead-1" in said and "needs a verdict" not in said
    )  # ids only, never a title
    assert await forgotten.sweep(hub.db, None, later + timedelta(hours=1)) == []  # once
    assert await forgotten.sweep(
        hub.db, None, later + timedelta(seconds=forgotten.REPEAT_S + 60)
    ) == [task]  # again after 12 h


async def test_a_review_with_a_verdict_or_in_a_stopped_team_or_no_reviewer_named_is_handled_right(
    hub, repo
):
    team = await setup(hub, repo)
    answered = await review_card(hub, team)
    async with hub.db.write() as c:
        await c.execute("UPDATE card_reviews SET verdict='APPROVE' WHERE task_id=?", (answered,))
    unasked = await review_card(hub, team, reviewer=None)
    later = datetime.now(UTC) + timedelta(hours=30)
    assert await forgotten.sweep(hub.db, None, later) == [
        unasked
    ]  # a verdict ends it; nobody named is said so
    assert any("no reviewer is named" in said for said in await review_dms(hub))
    async with hub.db.write() as c:
        await c.execute("UPDATE teams SET status='stopped' WHERE id='kg2'")
    assert (
        await forgotten.sweep(hub.db, None, later + timedelta(days=2)) == []
    )  # a stopped team is not nagged
