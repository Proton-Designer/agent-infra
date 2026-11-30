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


async def test_a_send_never_takes_a_card_in_review_or_gives_it_to_its_reviewer(hub, repo):
    team = await setup(hub, repo)
    handed = await card(hub, team, "In review", "review")
    r = await send(team, to="engineer-2", card_id=handed)  # "review this" to someone else
    assert r.status_code == 200 and f"hub-card reassign {handed} {E2}" in r.json()["line"], r.text
    assert (await who_has(hub, handed), await state_of(hub, handed)) == (E1, "review")
    r = await send(team, to="engineer-1", card_id=handed)  # a follow-up to its own assignee
    assert r.status_code == 200 and await state_of(hub, handed) == "review"
    doing = await card(hub, team, "Doing", "in_progress")
    async with hub.db.write() as c:  # its named reviewer, while the author works on a fix
        await c.execute(
            "INSERT INTO card_reviews(task_id, reviewer_id, requested_at) VALUES (?,?,'t')",
            (doing, E2),
        )
    r = await send(team, to="engineer-2", card_id=doing)
    assert r.status_code == 200 and await who_has(hub, doing) == E1, r.text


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
