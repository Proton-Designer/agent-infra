# ruff: noqa: F811
"""A card with two reviewers (migration 076): both are asked and chased, each while their own answer is missing; it takes the APPROVE of
both, and CHANGES of one sends it back; who may name, replace or remove them; and what one reviewer means stays as it was."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from hub.db.util import now
from hub.delivery import reminders
from hub.gates import evidence
from hub.rules import hygiene
from hub.teams import approval, derive, discipline, forgotten, reviews
from hub_teams.assets import hub_card
from tests.at_once import at_once
from tests.console.test_console import HX, login
from tests.delivery.conftest import hub  # noqa: F401
from tests.teams.test_derive import deploy, deployed, work
from tests.teams.test_shipped import give, notes, shipped
from tests.teams.test_truth import E1, card, git, merge, repo, setup, state_of  # noqa: F401

LEAD, E2 = "kg2-lead-1", "kg2-engineer-2"


@pytest.fixture(autouse=True)
def on(hub, monkeypatch):  # after the app: starting it reads the flag
    monkeypatch.setattr(derive, "ON", True)


async def stage(team, task: str, who: str = "e1", to: str = "review", **more: Any):
    return await team.call(who, "PUT", f"/v1/tasks/{task}/stage", json={"stage": to, **more})


async def named(hub, task: str) -> dict[int, tuple[str, str | None]]:
    return {r["seat"]: (r["reviewer_id"], r["verdict"]) for r in await reviews.named(hub.db, task)}


async def asked(hub, kind: str = "task_review") -> list[str]:
    """Whom the messages of this kind went to, in order."""
    rows = await hub.db.fetchall(
        "SELECT (SELECT o.agent_id FROM members o WHERE o.room_id=m.room_id AND o.agent_id != m.sender_id) AS who FROM messages m"
        " WHERE json_extract(m.data,'$.kind')=? ORDER BY m.seq",
        (kind,),
    )
    return [r["who"] for r in rows]


async def put(hub, sql: str, *args: Any) -> None:
    async with hub.db.write() as c:
        await c.execute(sql, args)


async def two(hub, repo: Path, tmp_path: Path, monkeypatch):
    """A card of engineer 1 with work on a branch, handed in to engineer 2 and the lead."""
    team = await setup(hub, repo)
    where = deployed(repo, tmp_path, monkeypatch)
    task = await card(hub, team, "Build X", "in_progress")
    tip = await work(team, repo, "engineer-1-x", "x", task)
    r = await stage(team, task, reviewer=E2, second_reviewer=LEAD)
    assert r.status_code == 200, r.text
    return team, where, task, tip


async def test_both_are_asked_and_the_card_completes_only_when_both_approve(
    hub, repo, tmp_path, monkeypatch
):
    team, where, task, tip = await two(hub, repo, tmp_path, monkeypatch)
    assert sorted(await asked(hub)) == [E2, LEAD]
    told = await hub.db.fetchall(
        "SELECT body FROM messages WHERE json_extract(data,'$.kind')='task_review' ORDER BY seq"
    )
    assert f"{LEAD} reviews it too" in told[0]["body"] and f"{E2} reviews it too" in told[1]["body"]
    for who in (E2, LEAD):
        assert task in (await discipline.brief(hub.db, who))["text"]
    merge(repo, "engineer-1-x", "Merge X")
    deploy(repo, where)
    await derive.run(hub.db)
    assert await state_of(hub, task) == "review"
    r = await give(team, task, "e2", "APPROVE")
    assert r.json()["waiting_for"] == [LEAD] and r.json()["state"] == "review"
    assert await approval.review(hub.db, task) == (True, None)
    await derive.run(hub.db)
    await hygiene.apply_refs(hub.db, None, "deployed", "c" * 40, [f"ship {task}"], "/elsewhere")
    assert await state_of(hub, task) == "review"  # by no way out
    assert await reviews.waiting(hub.db, E2) == []
    assert [r["id"] for r in await reviews.waiting(hub.db, LEAD)] == [task]
    r = await give(team, task, "lead", "APPROVE")
    assert "waiting_for" not in r.json()
    assert await approval.stands(hub.db, task)
    await derive.run(hub.db)
    assert await state_of(hub, task) == "completed"


@pytest.mark.parametrize("who", ["e2", "lead"])
async def test_changes_of_either_send_the_card_back_and_both_are_asked_again(
    hub, repo, tmp_path, monkeypatch, who
):
    team, _, task, _ = await two(hub, repo, tmp_path, monkeypatch)
    other = "lead" if who == "e2" else "e2"
    assert (await give(team, task, other, "APPROVE")).status_code == 200
    r = await give(team, task, who, "CHANGES")
    assert r.json()["state"] == "working" and "waiting_for" not in r.json()
    assert await approval.review(hub.db, task) == (True, "CHANGES")
    await work(team, repo, "engineer-1-x", "x2", task)
    before = len(await asked(hub))
    assert (await stage(team, task, reviewer=E2)).status_code == 200  # an old client: one reviewer
    assert await named(hub, task) == {1: (E2, None), 2: (LEAD, None)}
    assert sorted((await asked(hub))[before:]) == [E2, LEAD]


async def test_an_approve_after_changes_does_not_lose_the_other_ones(
    hub, repo, tmp_path, monkeypatch
):
    team, _, task, _ = await two(hub, repo, tmp_path, monkeypatch)
    await give(team, task, "e2", "APPROVE")
    await give(team, task, "lead", "CHANGES")
    r = await give(team, task, "lead", "APPROVE")  # taken back: nothing new was handed in
    assert r.json()["state"] == "review" and "waiting_for" not in r.json()
    assert await approval.stands(hub.db, task)


async def test_a_new_commit_needs_both_again(hub, repo, tmp_path, monkeypatch):
    team, _, task, old = await two(hub, repo, tmp_path, monkeypatch)
    for who in ("e2", "lead"):
        await give(team, task, who, "APPROVE")
    new = await work(team, repo, "engineer-1-x", "x2", task)
    assert await named(hub, task) == {1: (E2, None), 2: (LEAD, None)}
    later = datetime.now(UTC) + timedelta(hours=3)
    got = await forgotten.scan_moved_tips(hub.db, later)
    assert [c["id"] for c in got] == [task] and got[0]["reviewer"] == f"{E2} and {LEAD}"
    tip = {"kind": "moved_tip", "card": task, "tip": new[:12]}
    await give(team, task, "e2", "APPROVE", new)
    async with hub.db.write() as c:
        assert await reminders.stands(c, LEAD, tip)  # the second one has not said a word on it
    assert (await forgotten.scan_moved_tips(hub.db, later))[0]["reviewer"] == LEAD
    await give(team, task, "lead", "APPROVE", old)  # of the old commit: covers nothing newer
    assert not await approval.stands(hub.db, task)
    await give(team, task, "lead", "APPROVE", new)
    async with hub.db.write() as c:
        assert not await reminders.stands(c, LEAD, tip)
    assert await approval.stands(hub.db, task)
    assert await forgotten.scan_moved_tips(hub.db, later) == []


async def test_a_card_waiting_for_the_first_answer_of_one_has_no_moved_tip(
    hub, repo, tmp_path, monkeypatch
):
    team, _, task, _ = await two(hub, repo, tmp_path, monkeypatch)
    await give(team, task, "e2", "APPROVE")
    later = datetime.now(UTC) + timedelta(hours=3)
    assert await forgotten.scan_moved_tips(hub.db, later) == []


async def test_only_whoever_has_not_answered_is_chased(hub, repo, tmp_path, monkeypatch):
    team, where, task, _ = await two(hub, repo, tmp_path, monkeypatch)
    tomorrow = datetime.now(UTC) + timedelta(hours=25)
    [got] = await forgotten.scan_reviews(hub.db, tomorrow)
    assert [got["reviewer"], *(x["reviewer"] for x in got["also"])] == [E2, LEAD]
    await give(team, task, "e2", "APPROVE")
    [got] = await forgotten.scan_reviews(hub.db, tomorrow)
    assert (got["reviewer"], got["also"]) == (LEAD, [])
    await forgotten.sweep(hub.db, None, tomorrow)
    said = await hub.db.fetchone(
        "SELECT body FROM messages WHERE json_extract(data,'$.kind')='review_waiting'"
    )
    assert "one of its two verdicts missing" in said["body"] and E2 not in said["body"]
    merge(repo, "engineer-1-x", "Merge X")
    deploy(repo, where)
    await derive.run(hub.db)
    await derive.run(hub.db)
    assert await asked(hub, "verdict_chase") == [LEAD]  # once
    data = {"kind": "review_waiting", "card": task}
    async with hub.db.write() as c:
        assert await reminders.stands(c, LEAD, data)
    await give(team, task, "lead", "APPROVE")
    async with hub.db.write() as c:
        assert not await reminders.stands(c, LEAD, data)


async def test_both_are_chased_after_a_deploy_when_neither_answered(
    hub, repo, tmp_path, monkeypatch
):
    _, where, task, _ = await two(hub, repo, tmp_path, monkeypatch)
    merge(repo, "engineer-1-x", "Merge X")
    deploy(repo, where)
    await derive.run(hub.db)
    await derive.run(hub.db)
    assert sorted(await asked(hub, "verdict_chase")) == [E2, LEAD]


async def test_nobody_reviews_their_own_card_and_nobody_twice(hub, repo):
    team = await setup(hub, repo)
    task = await card(hub, team, "Build X", "in_progress")
    for bad in (
        {"second_reviewer": E1},
        {"second_reviewer": "nobody-here"},
        {"reviewer": E2, "second_reviewer": E2},
    ):
        r = await stage(team, task, **bad)
        assert r.status_code == 422, r.text
    assert await state_of(hub, task) == "working" and await named(hub, task) == {}
    r = await stage(team, task, to="complete", second_reviewer=E2)
    assert r.status_code == 422
    assert (await stage(team, task, reviewer=E2)).status_code == 200
    assert (await stage(team, task, second_reviewer=E2)).status_code == 422
    assert (await stage(team, task, second_reviewer=LEAD)).status_code == 200
    # the second reviewer takes the card over: they are its reviewer no more
    r = await team.call("lead", "POST", f"/v1/tasks/{task}/reassign", json={"assignee": LEAD})
    assert r.status_code == 200, r.text
    assert await named(hub, task) == {1: (E2, None)}


async def test_who_names_replaces_and_removes_a_reviewer(hub, repo):
    team = await setup(hub, repo)
    task = await card(hub, team, "Build X", "in_progress")
    assert (await stage(team, task, second_reviewer=E2)).status_code == 200
    assert await named(hub, task) == {1: (E2, None)}  # the only one there is: the reviewer
    assert (await stage(team, task, "e2", second_reviewer=LEAD)).status_code == 403
    assert (await stage(team, task, "lead", second_reviewer=LEAD)).status_code == 200
    assert await asked(hub) == [E2]  # nobody writes to themselves
    assert (await stage(team, task, "owner", second_reviewer=LEAD)).status_code == 200
    assert await asked(hub) == [E2]  # asked once is asked
    await give(team, task, "lead", "APPROVE")
    assert (await stage(team, task, "owner", second_reviewer="none")).status_code == 200
    assert await named(hub, task) == {1: (E2, None)}
    r = await give(team, task, "lead", "APPROVE")
    assert r.status_code == 403  # no reviewer any more
    # the first one goes and the second one stays, with what they said
    await stage(team, task, "owner", second_reviewer=LEAD)
    await give(team, task, "lead", "APPROVE")
    r = await stage(team, task, "owner", reviewer=LEAD, second_reviewer="none")
    assert r.status_code == 200 and await named(hub, task) == {1: (LEAD, "APPROVE")}
    assert await approval.stands(hub.db, task)


async def test_an_old_client_that_names_one_reviewer_changes_nothing_for_one(hub, repo):
    team = await setup(hub, repo)
    task = await card(hub, team, "Build X", "in_progress")
    r = await stage(team, task, reviewer=E2)
    assert r.json()["reviews"] == [{"reviewer": E2, "verdict": None, "by": None, "at": None}]
    assert "reviews it too" not in (
        await hub.db.fetchone("SELECT body FROM messages WHERE json_extract(data,'$.kind')='task_review'")
    )["body"]  # fmt: skip
    r = await stage(team, task, "lead", reviewer=LEAD)  # replaces, as ever
    assert await named(hub, task) == {1: (LEAD, None)}
    r = await give(team, task, "lead", "APPROVE")
    assert set(r.json()) <= {"message_id", "verdict", "state", "sha", "warning"}
    assert await approval.stands(hub.db, task)


async def test_ayman_speaks_for_both(hub, repo, tmp_path, monkeypatch):
    team, _, task, _ = await two(hub, repo, tmp_path, monkeypatch)
    r = await give(team, task, "owner", "APPROVE")
    assert "waiting_for" not in r.json()
    assert await named(hub, task) == {1: (E2, "APPROVE"), 2: (LEAD, "APPROVE")}
    assert await approval.stands(hub.db, task)


async def test_a_ship_by_the_lead_is_one_review_of_two(hub, repo, tmp_path, monkeypatch):
    team, where, task, tip = await two(hub, repo, tmp_path, monkeypatch)
    merge(repo, "engineer-1-x", "Merge X")
    got = await shipped(team, task, tip)
    assert got["recorded"] and got["line"].endswith(f"still waited for: the verdict of {E2}")
    assert await named(hub, task) == {1: (E2, None), 2: (LEAD, "APPROVE")}  # as the one they are
    deploy(repo, where)
    await derive.run(hub.db, after_deploy=True)
    assert await state_of(hub, task) == "review"
    await give(team, task, "e2", "APPROVE")
    await derive.run(hub.db)
    assert await state_of(hub, task) == "completed"


async def test_a_ship_never_answers_for_the_second_reviewer(hub, repo, tmp_path, monkeypatch):
    team, _, task, tip = await two(hub, repo, tmp_path, monkeypatch)
    # two others are asked, and the lead ships: that is the first answer, and the second one is still waited for
    await put(hub, "UPDATE card_reviews SET reviewer_id='kg2-other' WHERE task_id=?", task)
    await put(hub, "UPDATE card_second_reviews SET reviewer_id=? WHERE task_id=?", E2, task)
    merge(repo, "engineer-1-x", "Merge X")
    got = await shipped(team, task, tip)
    assert got["recorded"] and E2 in got["line"]
    assert await named(hub, task) == {1: ("kg2-other", "APPROVE"), 2: (E2, None)}
    assert not (await shipped(team, task, tip))["recorded"]
    await give(team, task, "e2", "CHANGES")
    got = await shipped(team, task, tip)
    assert not got["recorded"] and f"{E2} asked for changes" in got["line"]
    assert got["line"] in await notes(hub, task)


async def test_the_card_shows_who_answered_and_who_is_waited_for(hub, repo, tmp_path, monkeypatch):
    team, _, task, _ = await two(hub, repo, tmp_path, monkeypatch)
    await give(team, task, "e2", "APPROVE")
    r = await team.call("e1", "GET", "/v1/teams/kg2/pipeline")
    [shown] = r.json()["stages"]["review"]
    assert [(x["reviewer"], x["verdict"]) for x in shown["reviews"]] == [(E2, "APPROVE"), (LEAD, None)]  # fmt: skip
    assert reviews.words(shown["reviews"]) == [f"{E2} approved", f"waits for the review of {LEAD}"]
    c = await login(hub)
    popup = (await c.get(f"/dashboard/agents/teams/kg2/tasks/{task}", headers=HX)).text
    assert f"{E2} approved" in popup.lower() and f"waits for the review of {LEAD}" in popup.lower()
    board = (await c.get("/dashboard/fragments/work/teams/kg2/pipeline", headers=HX)).text
    assert f"waits for the review of {LEAD}" in board


async def test_a_second_review_is_asked_from_the_shell_beside_the_first(hub, repo):
    team = await setup(hub, repo)
    task = await card(hub, team, "Build X", "in_progress")

    async def send(to: str, **more: Any) -> str:
        r = await team.call(
            "lead", "POST", "/v1/pipeline/dispatch", json={"to": to, "card_id": task, "review": True, **more}
        )  # fmt: skip
        assert r.status_code == 200, r.text
        return r.json()["line"]

    await send("engineer-2")
    assert await state_of(hub, task) == "review"
    assert "it has two" in await send(LEAD, second=True)
    assert await named(hub, task) == {1: (E2, None), 2: (LEAD, None)}
    assert "it has two" in await send("engineer-2")  # asked once is asked
    assert await asked(hub) == [E2]
    await stage(team, task, "lead", second_reviewer="none")
    assert f"{E2} no longer is" in await send(LEAD)  # one reviewer is replaced, and that is said


def test_hub_card_passes_a_second_review_on(monkeypatch, tmp_path, capsys):
    bodies: list[dict[str, Any]] = []

    def call(path, body, tok, timeout):
        bodies.append(body)
        return 200, {"task_id": "01CARD", "verdict": "APPROVE", "sha": "a" * 40, "state": "review", "waiting_for": [LEAD]}  # fmt: skip

    monkeypatch.setenv("HUB_TOKEN", "t")
    monkeypatch.setattr(hub_card, "call", call)
    assert hub_card.main(["sent", "engineer-2", "--second-review", "01CARD"]) == 0
    assert bodies[0]["card_id"] == "01CARD" and bodies[0]["review"] and bodies[0]["second"]
    assert hub_card.main(["sent", "e2", "--second-review", "01A", "--review", "01B"]) == 2
    review = tmp_path / "r.md"
    review.write_text("APPROVE x@abc1234")
    assert hub_card.main(["verdict", "01CARD", "APPROVE", str(review)]) == 0
    assert f"still waited for: the verdict of {LEAD}" in capsys.readouterr().out


async def test_each_ones_runs_count_since_they_were_asked(hub, repo, tmp_path, monkeypatch):
    _, _, task, _ = await two(hub, repo, tmp_path, monkeypatch)
    late = (datetime.now(UTC) + timedelta(hours=2)).isoformat(timespec="milliseconds").replace("+00:00", "Z")  # fmt: skip
    await put(hub, "UPDATE card_second_reviews SET requested_at=? WHERE task_id=?", late, task)
    assert await evidence._handed_in(hub.db, E2, task) < now()
    assert await evidence._handed_in(hub.db, LEAD, task) == late


async def test_a_blocked_review_wakes_both_when_it_goes_on(hub, repo):
    team = await setup(hub, repo)
    task = await card(hub, team, "Build X", "in_progress")
    await stage(team, task, reviewer=E2, second_reviewer=LEAD)
    body = {"on_kind": "owner", "on_id": "ayman", "reason": "a key"}
    r = await team.call("e2", "POST", f"/v1/tasks/{task}/block", json=body)
    assert r.status_code == 200, r.text  # either of them may
    r = await team.call("e1", "POST", f"/v1/tasks/{task}/unblock", json={"note": "there"})
    assert r.status_code == 200, r.text
    assert sorted(await asked(hub, "task_unblocked")) == [E2, LEAD]


async def test_two_verdicts_at_the_same_moment_are_both_kept(hub, repo, tmp_path, monkeypatch):
    team, _, task, _ = await two(hub, repo, tmp_path, monkeypatch)
    await at_once(hub.db, give(team, task, "e2", "APPROVE"), give(team, task, "lead", "APPROVE"))
    assert await named(hub, task) == {1: (E2, "APPROVE"), 2: (LEAD, "APPROVE")}
    assert await approval.stands(hub.db, task)


async def test_approve_and_changes_at_the_same_moment_send_it_back(
    hub, repo, tmp_path, monkeypatch
):
    team, _, task, _ = await two(hub, repo, tmp_path, monkeypatch)
    await at_once(hub.db, give(team, task, "e2", "APPROVE"), give(team, task, "lead", "CHANGES"))
    assert await approval.review(hub.db, task) == (True, "CHANGES")


async def test_a_verdict_of_somebody_replaced_at_that_moment_does_not_count(hub, repo):
    team = await setup(hub, repo)
    task = await card(hub, team, "Build X", "in_progress")
    await stage(team, task, reviewer=E2)
    await at_once(
        hub.db, stage(team, task, "owner", reviewer=LEAD), give(team, task, "e2", "APPROVE")
    )
    assert await named(hub, task) == {1: (LEAD, None)}


async def test_the_code_before_this_one_runs_on_the_new_database(hub, repo, tmp_path, monkeypatch):
    """What that code writes, on a card with two reviewers: it sees the first one, and leaves nothing that would hold the card."""
    team, _, task, _ = await two(hub, repo, tmp_path, monkeypatch)
    ts = now()
    await put(
        hub,
        "INSERT INTO card_reviews(task_id, sha, reviewer_id, requested_at, verdict, verdict_by, verdict_at) VALUES (?,'',?,?,?,?,?)"
        " ON CONFLICT(task_id, sha) DO UPDATE SET verdict=excluded.verdict, verdict_by=excluded.verdict_by, verdict_at=excluded.verdict_at",
        task, E2, ts, "APPROVE", E2, ts,
    )  # fmt: skip
    assert await named(hub, task) == {1: (E2, "APPROVE"), 2: (LEAD, None)}
    # its reassign knows only the first table
    await put(hub, "UPDATE tasks SET assignee_id=? WHERE message_id=?", LEAD, task)
    await put(hub, "DELETE FROM card_reviews WHERE task_id=? AND reviewer_id=?", task, LEAD)
    assert await named(hub, task) == {1: (E2, "APPROVE")}
    # its hand-in clears both
    await put(hub, "UPDATE tasks SET state='working' WHERE message_id=?", task)
    await put(hub, "UPDATE tasks SET state='review' WHERE message_id=?", task)
    assert await named(hub, task) == {1: (E2, None)}


# ------------------------------------------------------------------------------------------------ a card never waits for nobody
async def test_an_approve_does_not_undo_the_changes_of_the_other_one(
    hub, repo, tmp_path, monkeypatch
):
    team, _, task, _ = await two(hub, repo, tmp_path, monkeypatch)
    await give(team, task, "e2", "CHANGES")
    r = await give(team, task, "lead", "APPROVE")
    assert r.json()["state"] == "working" and f"{E2} asked for changes" in r.json()["warning"]
    assert await state_of(hub, task) == "working"  # its author has it, not a review nobody owes
    assert await named(hub, task) == {1: (E2, "CHANGES"), 2: (LEAD, "APPROVE")}
    r = await give(team, task, "e2", "APPROVE")  # taken back
    assert r.json()["state"] == "review" and await approval.stands(hub.db, task)


@pytest.mark.parametrize("values", [("APPROVE", "APPROVE"), ("CHANGES", "APPROVE"), ("APPROVE", "CHANGES")])  # fmt: skip
async def test_whatever_two_say_at_the_same_moment_the_card_goes_where_both_leave_it(
    hub, repo, tmp_path, monkeypatch, values
):
    team, _, task, _ = await two(hub, repo, tmp_path, monkeypatch)
    got = await at_once(hub.db, give(team, task, "e2", values[0]), give(team, task, "lead", values[1]))  # fmt: skip
    assert [r.status_code for r in got] == [200, 200]
    assert await named(hub, task) == {1: (E2, values[0]), 2: (LEAD, values[1])}
    both = values == ("APPROVE", "APPROVE")
    assert await approval.stands(hub.db, task) is both
    if both:  # the first of them is told whom it still waits for, the last one nothing
        assert sum("waiting_for" in r.json() for r in got) == 1
    assert await state_of(hub, task) == ("review" if both else "working")


async def test_a_verdict_beside_the_removal_of_its_reviewer(hub, repo, tmp_path, monkeypatch):
    team, _, task, _ = await two(hub, repo, tmp_path, monkeypatch)
    await give(team, task, "e2", "APPROVE")
    got = await at_once(
        hub.db,
        stage(team, task, "owner", second_reviewer="none"),
        give(team, task, "lead", "CHANGES"),
    )
    assert got[0].status_code == 200 and got[1].status_code in (200, 403)
    assert await named(hub, task) == {1: (E2, "APPROVE")}
    assert await state_of(hub, task) == ("working" if got[1].status_code == 200 else "review")


async def test_a_reviewer_who_is_given_the_card_at_the_same_moment_is_not_its_reviewer(hub, repo):
    team = await setup(hub, repo)
    task = await card(hub, team, "Build X", "in_progress")
    await stage(team, task, reviewer=LEAD)
    r, _ = await at_once(
        hub.db,
        stage(team, task, "lead", second_reviewer=E2),
        team.call("lead", "POST", f"/v1/tasks/{task}/reassign", json={"assignee": E2}),
    )
    assert r.status_code in (200, 409) and await named(hub, task) == {1: (LEAD, None)}


async def test_whoever_takes_a_card_over_reviews_it_no_more_by_any_path(
    hub, repo, tmp_path, monkeypatch
):
    team, _, task, _ = await two(hub, repo, tmp_path, monkeypatch)
    await put(hub, "UPDATE tasks SET state='submitted', assignee_id=NULL WHERE message_id=?", task)
    async with hub.db.write() as c:  # claimed, by whatever path, not reassigned
        await c.execute(
            "UPDATE tasks SET state='working', assignee_id=? WHERE message_id=?", (E2, task)
        )
    assert await named(hub, task) == {2: (LEAD, None)}
    assert (await stage(team, task, "e2", reviewer=E1)).status_code == 200
    assert await named(hub, task) == {1: (E1, None), 2: (LEAD, None)}


@pytest.mark.parametrize("who", ["reviewer", "second_reviewer"])
async def test_what_a_replaced_reviewer_approved_is_no_answer_of_the_new_one(
    hub, repo, tmp_path, monkeypatch, who
):
    team, where, task, _ = await two(hub, repo, tmp_path, monkeypatch)
    await give(team, task, "e2", "APPROVE")
    await give(team, task, "lead", "APPROVE")
    await hub.make("kg2-other", scopes=["hub:read", "hub:send", "hub:tasks"])
    await put(
        hub,
        "INSERT INTO team_members(team_id, agent_id, role_title, model, added_at) VALUES ('kg2','kg2-other','E','m','t')",
    )
    r = await stage(team, task, "owner", **{who: "kg2-other"})
    assert r.status_code == 200, r.text
    merge(repo, "engineer-1-x", "Merge X")
    deploy(repo, where)
    await derive.run(hub.db)
    assert await state_of(hub, task) == "review"
    tomorrow = datetime.now(UTC) + timedelta(hours=25)
    assert await forgotten.scan_moved_tips(hub.db, tomorrow) == []  # they approved no earlier one
    [got] = await forgotten.scan_reviews(hub.db, tomorrow)
    assert (got["reviewer"], got["also"]) == ("kg2-other", [])


async def test_one_who_asked_for_changes_is_chased_when_it_is_handed_in_again(
    hub, repo, tmp_path, monkeypatch
):
    team, _, task, _ = await two(hub, repo, tmp_path, monkeypatch)
    await give(team, task, "e2", "APPROVE")
    await give(team, task, "lead", "CHANGES")
    new = await work(team, repo, "engineer-1-x", "x2", task)
    await stage(team, task, reviewer=E2)
    await give(team, task, "e2", "APPROVE", new)
    tomorrow = datetime.now(UTC) + timedelta(hours=25)
    [got] = await forgotten.scan_reviews(hub.db, tomorrow)
    assert got["reviewer"] == LEAD and got["answered"]
    assert await forgotten.sweep(hub.db, None, tomorrow) == [task]


async def test_a_card_handed_in_again_without_a_new_commit_waits_for_both(
    hub, repo, tmp_path, monkeypatch
):
    team, where, task, _ = await two(hub, repo, tmp_path, monkeypatch)
    await give(team, task, "e2", "APPROVE")
    await give(team, task, "lead", "CHANGES")
    await stage(team, task)  # its author does not agree, and names nobody
    tomorrow = datetime.now(UTC) + timedelta(hours=25)
    [got] = await forgotten.scan_reviews(hub.db, tomorrow)
    assert [got["reviewer"], *(x["reviewer"] for x in got["also"])] == [E2, LEAD]
    merge(repo, "engineer-1-x", "Merge X")  # what the first one approved is in: that stands
    [got] = await forgotten.scan_reviews(hub.db, tomorrow)
    assert (got["reviewer"], got["also"]) == (LEAD, [])


@pytest.mark.parametrize("how", ["revoked", "out of the team"])
async def test_a_second_reviewer_who_is_gone_is_told_to_the_lead(
    hub, repo, tmp_path, monkeypatch, how
):
    team, where, task, tip = await two(hub, repo, tmp_path, monkeypatch)
    await stage(team, task, "owner", reviewer=LEAD, second_reviewer="none")
    await stage(team, task, "owner", second_reviewer=E2)
    await give(team, task, "lead", "APPROVE")
    if how == "revoked":
        await put(hub, "UPDATE agents SET revoked_at='t' WHERE id=?", E2)
    else:
        await put(hub, "UPDATE team_members SET removed_at='t' WHERE agent_id=?", E2)
    assert await forgotten.sweep(hub.db, None, datetime.now(UTC) + timedelta(hours=25)) == [task]
    said = await hub.db.fetchone(
        "SELECT body FROM messages WHERE json_extract(data,'$.kind')='review_waiting'"
    )
    assert f"{E2} was asked and is gone" in said["body"] and "second_reviewer, or `none`" in said["body"]  # fmt: skip
    merge(repo, "engineer-1-x", "Merge X")
    deploy(repo, where)
    assert (await stage(team, task, "lead", second_reviewer="none")).status_code == 200
    await derive.run(hub.db)
    assert await state_of(hub, task) == "completed"


async def test_a_reviewer_who_approved_and_is_gone_is_told_when_the_tip_moves(
    hub, repo, tmp_path, monkeypatch
):
    team, _, task, _ = await two(hub, repo, tmp_path, monkeypatch)
    for who in ("e2", "lead"):
        await give(team, task, who, "APPROVE")
    await work(team, repo, "engineer-1-x", "x2", task)
    await put(hub, "UPDATE agents SET revoked_at='t' WHERE id=?", E2)
    later = datetime.now(UTC) + timedelta(hours=3)
    [got] = await forgotten.scan_moved_tips(hub.db, later)
    assert got["reviewer"] == f"{E2} (gone since: name somebody else) and {LEAD}"
    assert await forgotten.sweep(hub.db, None, later) == [task]


async def test_the_merge_gate_needs_both(hub, repo, tmp_path, monkeypatch):
    from hub.gates import service as gates
    from hub.teams import blocking

    team, _, task, tip = await two(hub, repo, tmp_path, monkeypatch)
    monkeypatch.setattr(blocking, "_on", lambda: True)
    asked_of: list[str] = []

    async def check(db, notifier, gate, agent, why, **kw):
        asked_of.append(why)
        return await real(db, notifier, gate, agent, why, **kw)

    real = gates.check
    monkeypatch.setattr(gates, "check", check)

    async def merging() -> None:
        await blocking.merge(hub.db, None, LEAD, [task], False, [tip], str(repo))

    await give(team, task, "e2", "APPROVE")
    await merging()
    assert asked_of == [f"card {task} has no APPROVE in review"]
    await give(team, task, "lead", "APPROVE")
    await merging()
    assert len(asked_of) == 1
    assert git(repo, "rev-parse", "engineer-1-x") == tip


# ------------------------------------------------------------------------------------------------ two were asked for, so two answer
FEWER = {
    "removes the second": {"second_reviewer": "none"},
    "replaces the second": {"second_reviewer": "kg2-engineer-3"},
    "keeps the second instead of the first": {"reviewer": LEAD, "second_reviewer": "none"},
    "another instead of both": {"reviewer": "kg2-engineer-3", "second_reviewer": "none"},
    "the first as second of another": {"reviewer": "kg2-engineer-3", "second_reviewer": E2},
}


async def third(hub, team) -> None:
    team.tok["e3"] = await hub.make("kg2-engineer-3", scopes=["hub:read", "hub:send", "hub:tasks"])
    r = await team.call("owner", "POST", "/v1/teams/kg2/members", json={"agent_id": "kg2-engineer-3", "role_title": "Engineer", "model": "sonnet", "parent_agent_id": LEAD})  # fmt: skip
    assert r.status_code < 300, r.text


@pytest.mark.parametrize("namer", ["e1", "lead", "owner"])
@pytest.mark.parametrize("how", FEWER)
async def test_the_assignee_takes_no_verdict_away(hub, repo, how, namer):
    team = await setup(hub, repo)
    await third(hub, team)
    task = await card(hub, team, "Build X", "review")
    r = await stage(team, task, namer, reviewer=E2, second_reviewer=LEAD)
    assert r.status_code == 200, r.text
    both = {1: (E2, None), 2: (LEAD, None)}
    for at in ("review", "in_progress"):
        if at == "in_progress":  # also with the hand-in itself: refused before the card moves
            await stage(team, task, to="in_progress")
        r = await stage(team, task, **FEWER[how])
        assert r.status_code == 403 and "never the card's assignee" in r.json()["detail"], r.text
        assert await named(hub, task) == both
        assert await state_of(hub, task) == ("review" if at == "review" else "working")
    await stage(team, task)
    assert (await stage(team, task, "lead", **FEWER[how])).status_code == 200  # the lead may
    assert await named(hub, task) != both


async def test_the_assignee_still_replaces_the_first_one(hub, repo):
    team = await setup(hub, repo)
    await third(hub, team)
    task = await card(hub, team, "Build X", "in_progress")
    await stage(team, task, reviewer=E2, second_reviewer=LEAD)
    assert (await stage(team, task, reviewer="kg2-engineer-3")).status_code == 200
    assert await named(hub, task) == {1: ("kg2-engineer-3", None), 2: (LEAD, None)}


async def test_a_lead_who_holds_the_card_takes_none_away_and_ayman_does(hub, repo):
    team = await setup(hub, repo)
    await third(hub, team)
    task = await card(hub, team, "Build X", "in_progress")
    await team.call("lead", "POST", f"/v1/tasks/{task}/reassign", json={"assignee": LEAD})
    r = await stage(team, task, "lead", reviewer=E2, second_reviewer="kg2-engineer-3")
    assert r.status_code == 200, r.text
    assert (await stage(team, task, "lead", second_reviewer="none")).status_code == 403
    assert (await stage(team, task, "owner", second_reviewer="none")).status_code == 200


async def test_whoever_asked_for_the_second_takes_it_back_unless_the_card_was_theirs(hub, repo):
    """A card in review whose holder is gone: any member can move it."""
    team = await setup(hub, repo)
    await third(hub, team)
    task = await card(hub, team, "Build X", "review")
    await put(hub, "UPDATE tasks SET assignee_id=NULL WHERE message_id=?", task)
    assert (await stage(team, task, "e2", reviewer=LEAD, second_reviewer="kg2-engineer-3")).status_code == 200  # fmt: skip
    assert (await stage(team, task, "e1", second_reviewer="none")).status_code == 403
    assert (await stage(team, task, "e2", second_reviewer="none")).status_code == 200
    # named again, taken over, given back: no longer theirs to take away
    await stage(team, task, "e2", second_reviewer="kg2-engineer-3")
    for holder in (E2, None):
        await put(hub, "UPDATE tasks SET assignee_id=? WHERE message_id=?", holder, task)
    assert (await stage(team, task, "e2", second_reviewer="none")).status_code == 403


@pytest.mark.parametrize("by", ["stage", "claim"])
async def test_one_of_two_reviewers_does_not_claim_the_card(hub, repo, by):
    team = await setup(hub, repo)
    task = await card(hub, team, "Build X", "in_progress")
    await stage(team, task, reviewer=E2, second_reviewer=LEAD)
    await put(hub, "UPDATE tasks SET state='submitted', assignee_id=NULL WHERE message_id=?", task)
    if by == "stage":
        r = await stage(team, task, "e2", "in_progress")
    else:
        r = await team.call("e2", "POST", f"/v1/tasks/{task}/claim")
    assert r.status_code == 409 and "one of the two reviewers" in r.text, r.text
    assert await named(hub, task) == {1: (E2, None), 2: (LEAD, None)}
    r = await team.call("lead", "POST", f"/v1/tasks/{task}/reassign", json={"assignee": E2})
    assert r.status_code == 200 and await named(hub, task) == {2: (LEAD, None)}
    said = await hub.db.fetchone("SELECT 1 FROM messages WHERE body LIKE ?", (f"%{LEAD} is the only one now%",))  # fmt: skip
    assert said is not None


@pytest.mark.parametrize("by", ["stage", "update"])
async def test_the_assignee_does_not_complete_it_before_both_approved(
    hub, repo, tmp_path, monkeypatch, by
):
    team, _, task, _ = await two(hub, repo, tmp_path, monkeypatch)

    async def done(who: str = "e1"):
        if by == "stage":
            return await stage(team, task, who, "complete")
        return await team.call(who, "PUT", f"/v1/tasks/{task}", json={"state": "completed"})

    assert (await give(team, task, "e2", "APPROVE")).status_code == 200
    r = await done()
    assert r.status_code == 409 and f"APPROVE of {LEAD}" in r.text, r.text
    assert await state_of(hub, task) == "review"
    assert (await give(team, task, "lead", "APPROVE")).status_code == 200
    assert (await done()).status_code == 200, r.text
