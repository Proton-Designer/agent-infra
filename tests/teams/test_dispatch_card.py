# ruff: noqa: F811
"""PIPELINE-DERIVE step 3: a task typed into a member's pane is a card in progress (POST /v1/pipeline/dispatch, `hub-card sent`)."""

from __future__ import annotations

from typing import Any

import pytest

from hub.teams import truth
from hub_teams.assets import hub_card
from tests.delivery.conftest import hub  # noqa: F401
from tests.teams.test_truth import E1, card, repo, setup, state_of  # noqa: F401

E2 = "kg2-engineer-2"


async def send(team, by: str = "lead", /, **body: Any):
    return await team.call(by, "POST", "/v1/pipeline/dispatch", json=body)


async def test_a_sent_card_goes_in_progress_and_a_new_title_makes_one(hub, repo):
    team = await setup(hub, repo)
    waiting = await card(hub, team, "Queued", "backlog")
    r = await send(team, to="engineer-1", card_id=waiting)
    assert r.status_code == 200 and r.json()["stage"] == "in_progress", r.text
    assert await state_of(hub, waiting) == "working"
    r = await send(team, to="engineer-2", title="Fix the thing", details="Spec: /x")
    assert r.status_code == 200 and r.json()["assignee_id"] == E2, r.text
    row = await hub.db.fetchone("SELECT * FROM tasks WHERE message_id=?", (r.json()["task_id"],))
    assert (row["state"], row["assignee_id"], row["title"]) == ("working", E2, "Fix the thing")


async def who_has(hub, task: str) -> str:
    return (await hub.db.fetchone("SELECT assignee_id FROM tasks WHERE message_id=?", (task,)))[
        "assignee_id"
    ]


async def test_a_card_sent_to_another_member_becomes_theirs(hub, repo):
    team = await setup(hub, repo)
    queued = await card(hub, team, "Queued", "backlog")
    r = await send(team, to="engineer-2", card_id=queued)
    assert r.status_code == 200 and r.json()["assignee_id"] == E2, r.text
    assert E1 in r.json()["line"] and r.json()["stage"] == "in_progress"
    assert (await who_has(hub, queued), await state_of(hub, queued)) == (E2, "working")
    doing = await card(hub, team, "Doing", "in_progress")
    assert (await send(team, to="engineer-2", card_id=doing)).status_code == 200
    assert (await who_has(hub, doing), await state_of(hub, doing)) == (E2, "working")
    mine = await team.call("e2", "PUT", f"/v1/tasks/{doing}/stage", json={"stage": "review"})
    assert mine.status_code == 200, mine.text  # what refused the new owner before


async def reviewer_of(hub, task: str) -> tuple[Any, Any] | None:
    r = await hub.db.fetchone(
        "SELECT reviewer_id, verdict FROM card_reviews WHERE task_id=? AND sha=''", (task,)
    )
    return (r["reviewer_id"], r["verdict"]) if r else None


async def test_a_card_in_review_sent_to_another_member_names_them_its_reviewer(hub, repo):
    team = await setup(hub, repo)
    handed = await card(hub, team, "In review", "review")
    r = await send(team, to="engineer-2", card_id=handed)  # "review this"
    assert r.status_code == 200 and "named its reviewer" in r.json()["line"], r.text
    assert (await who_has(hub, handed), await state_of(hub, handed)) == (E1, "review")
    assert await reviewer_of(hub, handed) == (E2, None)
    r = await send(team, to="engineer-2", card_id=handed)  # again: asked once is asked
    assert r.status_code == 200 and "is its reviewer" in r.json()["line"], r.text
    r = await send(team, to="engineer-1", card_id=handed)  # a follow-up to its own assignee
    assert r.status_code == 200 and await state_of(hub, handed) == "review"
    assert await reviewer_of(hub, handed) == (E2, None)


async def test_a_verdict_already_given_is_not_wiped_by_a_send(hub, repo):
    team = await setup(hub, repo)
    handed = await card(hub, team, "Approved", "review")
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO card_reviews(task_id, reviewer_id, requested_at, verdict) VALUES (?,?,'t','APPROVE')",
            (handed, "kg2-lead-1"),
        )
    r = await send(team, to="engineer-2", card_id=handed)
    assert r.status_code == 200 and "APPROVE" in r.json()["line"], r.text
    assert await reviewer_of(hub, handed) == ("kg2-lead-1", "APPROVE")


async def test_a_named_reviewer_or_a_blocked_card_is_never_reassigned(hub, repo):
    team = await setup(hub, repo)
    doing = await card(hub, team, "Doing", "in_progress")
    async with hub.db.write() as c:  # its named reviewer, while the author works on a fix
        await c.execute(
            "INSERT INTO card_reviews(task_id, reviewer_id, requested_at) VALUES (?,?,'t')",
            (doing, E2),
        )
    r = await send(team, to="engineer-2", card_id=doing)
    assert r.status_code == 200 and await who_has(hub, doing) == E1, r.text
    stuck = await card(hub, team, "Stuck", "in_progress")
    r = await team.call(
        "e1",
        "POST",
        f"/v1/tasks/{stuck}/block",
        json={"on_kind": "owner", "on_id": "ayman", "reason": "needs him"},
    )
    assert r.status_code < 300, r.text
    r = await send(team, to="engineer-2", card_id=stuck)
    assert r.status_code == 200 and await who_has(hub, stuck) == E1, r.text


async def test_what_dispatch_refuses(hub, repo, monkeypatch):
    team = await setup(hub, repo)
    task = await card(hub, team, "Guarded", "backlog")
    assert (await send(team, "e2", to="engineer-1", card_id=task)).status_code == 403
    assert (
        await send(team, "e2", to="engineer-1", title="Mine now", team="kg2")
    ).status_code == 403
    assert (await send(team, to="engineer-1", card_id="01NOPE")).status_code == 404
    assert (await send(team, to="nobody", title="For nobody")).status_code == 422
    assert (await send(team, to="engineer-1")).status_code == 422  # neither
    assert (await send(team, to="engineer-1", card_id=task, title="x")).status_code == 422  # both
    assert await state_of(hub, task) == "submitted"
    monkeypatch.setattr(truth, "ON", False)
    assert (await send(team, to="engineer-1", card_id=task)).status_code == 404


@pytest.mark.parametrize(
    ("status", "answer", "code"),
    [
        (200, {"task_id": "01CARD", "stage": "in_progress", "line": ""}, 0),
        (0, {}, 4),  # hub away
        (503, {}, 4),
        (404, {"detail": {"code": "not_found", "message": "HUB_PIPELINE_TRUTH is off"}}, 4),
        (404, {"detail": "Not Found"}, 4),  # a hub without the route
        (404, {"detail": "task not found"}, 1),
        (403, {"detail": "only the lead"}, 1),
    ],
)
def test_hub_card_sent_says_whether_the_message_may_go(monkeypatch, capsys, status, answer, code):
    monkeypatch.setenv("HUB_TOKEN", "t-secret")
    monkeypatch.setattr(hub_card, "call", lambda *a: (status, answer))
    assert hub_card.main(["sent", "engineer-1", "--card", "01CARD"]) == code
    assert capsys.readouterr().out.strip() == ("01CARD" if code == 0 else "")


async def test_a_review_send_names_the_reviewer_puts_a_card_in_progress_in_review_and_reassigns_nothing(
    hub, repo
):
    team = await setup(hub, repo)
    for stage, state in (
        ("backlog", "submitted"),
        (
            "in_progress",
            "review",
        ),  # CARD-TRUTH B4: the request moves a card in progress into review itself
        ("review", "review"),
    ):
        task = await card(hub, team, f"At {stage}", stage)
        r = await send(team, to="engineer-2", card_id=task, review=True)
        assert r.status_code == 200 and "reviewer" in r.json()["line"], r.text
        assert (await who_has(hub, task), await state_of(hub, task)) == (E1, state)
        assert await reviewer_of(hub, task) == (E2, None)
        r = await send(team, to="engineer-2", card_id=task)  # a later plain send leaves it theirs
        assert r.status_code == 200 and await who_has(hub, task) == E1, r.text
    assert (await send(team, to="engineer-1", card_id=task, review=True)).status_code == 422
    assert (await send(team, to="nobody", card_id=task, review=True)).status_code == 422
    assert (await send(team, to="engineer-2", title="x", review=True)).status_code == 422
    assert (await send(team, "e2", to="engineer-2", card_id=task, review=True)).status_code == 403
    assert await reviewer_of(hub, task) == (E2, None)


def test_hub_card_sent_passes_a_review_on(monkeypatch, capsys):
    monkeypatch.setenv("HUB_TOKEN", "t-secret")
    asked = []
    monkeypatch.setattr(
        hub_card, "call", lambda *a: asked.append(a[1]) or (200, {"task_id": "01CARD"})
    )
    assert hub_card.main(["sent", "engineer-2", "--review", "01CARD"]) == 0
    assert asked[0]["review"] is True and asked[0]["card_id"] == "01CARD"
    assert hub_card.main(["sent", "engineer-2", "--review", "01A", "--card", "01B"]) == 2
