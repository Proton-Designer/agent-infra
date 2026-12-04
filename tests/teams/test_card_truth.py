# ruff: noqa: F811
"""CARD-TRUTH A: a branch is bound to a card only by an explicit card id, a finished card is never silently rebound, and a card that
is live but waits for its reviewer's verdict is chased (DISK-LEAK and SUPERVISOR-MEM sat in review for a day)."""

from __future__ import annotations

from hub.teams import derive, truth
from tests.delivery.conftest import hub  # noqa: F401
from tests.teams.test_binding import bound, send
from tests.teams.test_reviews import LEAD, deployed, say, ship, stage
from tests.teams.test_truth import card, git, repo, setup, state_of  # noqa: F401


async def test_a_commit_naming_no_card_is_not_bound_to_the_members_open_card(hub, repo):
    """eng1-hub-wait was bound to an old card because the member had one card in progress."""
    team = await setup(hub, repo)
    old = await card(hub, team, "Old work", "in_progress")
    r = await send(team, repo, "engineer-1-new")
    assert r.json()["task_id"] is None and "hub-card new" in r.json()["line"], r.text
    assert await bound(hub, repo, "engineer-1-new") is None
    assert await state_of(hub, old) == "working"


async def test_the_card_id_in_the_branch_name_or_a_trailer_binds_that_card(hub, repo):
    team = await setup(hub, repo)
    a = await card(hub, team, "Named by branch", "in_progress")
    b = await card(hub, team, "Named by trailer", "in_progress")
    await card(hub, team, "Bystander", "in_progress")
    assert (await send(team, repo, f"eng1-{a}")).json()["task_id"] == a
    assert (await send(team, repo, "eng1-other", cards=[b])).json()["task_id"] == b
    assert await bound(hub, repo, "eng1-other") == b


async def test_a_branch_bound_to_a_finished_card_is_not_rebound_or_nulled(hub, repo, monkeypatch):
    monkeypatch.setattr(
        derive, "ON", True
    )  # production: a NAMED finished card reopens, an earlier binding must not
    team = await setup(hub, repo)
    done = await card(hub, team, "Shipped", "in_progress")
    await send(team, repo, "engineer-1-d", cards=[done])
    async with hub.db.write() as c:
        await c.execute("UPDATE tasks SET state='completed' WHERE message_id=?", (done,))
    fresh = await card(hub, team, "Next work", "in_progress")
    r = await send(team, repo, "engineer-1-d")
    assert r.json()["task_id"] is None and "finished card" in r.json()["line"], r.text
    assert await bound(hub, repo, "engineer-1-d") == done  # still the finished card, no silent move
    assert await state_of(hub, fresh) == "working"
    assert await state_of(hub, done) == "completed"  # not reopened by a commit that names nothing
    assert (await send(team, repo, "engineer-1-d", cards=[fresh])).json()["task_id"] == fresh


async def chases(hub, task: str) -> int:
    row = await hub.db.fetchone(
        "SELECT COUNT(*) AS n FROM messages WHERE json_extract(data,'$.kind')='verdict_chase'"
        " AND json_extract(data,'$.card')=?",
        (task,),
    )
    return row["n"]


async def test_a_live_card_waiting_for_its_reviewer_is_chased_once_and_completes_on_approve(
    hub, repo, tmp_path, monkeypatch
):
    monkeypatch.setattr(derive, "ON", True)
    deploy, note, (team, task) = await deployed(hub, repo, tmp_path, monkeypatch)
    await send(team, repo, "engineer-1-w", cards=[task], sha=git(repo, "rev-parse", "engineer-1-w"))
    assert (await stage(team, task, "review", note=note, reviewer=LEAD)).status_code == 200
    await ship(hub, repo, deploy)
    assert await state_of(hub, task) == "review"  # live, held for the verdict on purpose
    assert await chases(hub, task) == 1  # and the reviewer was told, with the command
    await ship_again(hub, deploy)
    assert await chases(hub, task) == 1  # once per (card, live commit)
    assert (await say(team, task, "lead", "APPROVE")).status_code == 200
    await ship_again(hub, deploy)
    assert await state_of(hub, task) == "completed"


async def ship_again(hub, deploy) -> None:
    await truth.sweep(hub.db, None)
