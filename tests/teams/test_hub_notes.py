"""NIGHT-20: a note the hub words itself never goes out under Ayman's name. Words he typed still do."""

from __future__ import annotations

from hub.teams import blockers
from tests.delivery.conftest import hub  # noqa: F401
from tests.teams.test_card_lists import block, move
from tests.teams.test_truth import E1, card, repo, setup  # noqa: F401

LEAD, E2 = "kg2-lead-1", "kg2-engineer-2"


async def notes(hub, to: str, kind: str) -> list[tuple[str, str]]:  # noqa: F811
    rows = await hub.db.fetchall(
        "SELECT m.sender_id, m.body FROM messages m JOIN members x ON x.room_id=m.room_id AND x.agent_id=?"
        " JOIN rooms r ON r.id=m.room_id AND r.kind='dm' WHERE json_extract(m.data,'$.kind')=? ORDER BY m.seq",
        (to, kind),
    )
    return [(r["sender_id"], r["body"]) for r in rows]


async def test_ayman_unblocking_by_hand_sends_the_hubs_note_as_the_hub(hub, repo):  # noqa: F811
    t = await setup(hub, repo)
    k = await card(hub, t, "Lay the floor", "in_progress")
    await block(t, k)
    assert (await move(t, "owner", k, "in_progress")).status_code == 200
    ((sender, body),) = await notes(hub, E1, "task_unblocked")
    assert sender == "system" and body.startswith("Unblocked: 'Lay the floor'")
    inbox = (await t.call("e1", "GET", "/v1/inbox?limit=50")).json()["messages"]
    (got,) = [m for m in inbox if m["content"].startswith("Unblocked:")]
    assert got["trust"] != "owner_verified"


async def test_a_note_he_types_is_still_his(hub, repo):  # noqa: F811
    t = await setup(hub, repo)
    k = await card(hub, t, "Lay the floor", "in_progress")
    await block(t, k)
    assert (await move(t, "owner", k, "in_progress", note="use the oak")).status_code == 200
    ((sender, body),) = await notes(hub, E1, "task_unblocked")
    assert sender == "ayman" and "use the oak" in body


async def test_ayman_finishing_a_task_opens_the_waiting_one_with_the_hubs_note(hub, repo):  # noqa: F811
    t = await setup(hub, repo)
    first = await card(hub, t, "Lay the floor", "in_progress")
    r = await t.call("lead", "POST", "/v1/teams/kg2/tasks", json={"title": "Paint", "assignee": E1, "after": first})  # fmt: skip
    assert r.status_code == 201, r.text
    assert (await move(t, "owner", first, "complete")).status_code == 200
    await blockers.clear(hub.db, hub.app.state)
    ((sender, body),) = await notes(hub, E1, "task_unblocked")
    assert sender == "system" and "is complete" in body


async def test_a_review_request_and_a_bare_send_back_from_him_are_the_hubs(hub, repo):  # noqa: F811
    t = await setup(hub, repo)
    k = await card(hub, t, "Lay the floor", "in_progress")
    assert (await move(t, "owner", k, "review", reviewer=E2)).status_code == 200
    assert [s for s, _ in await notes(hub, E2, "task_review")] == ["system"]
    assert (await move(t, "owner", k, "in_progress")).status_code == 200
    assert [s for s, _ in await notes(hub, E1, "task_sent_back")] == ["system"]
    assert (await move(t, "owner", k, "review")).status_code == 200
    assert (await move(t, "owner", k, "in_progress", note="the edge")).status_code == 200
    assert [s for s, _ in await notes(hub, E1, "task_sent_back")] == ["system", "ayman"]


async def test_yours_now_from_him_is_the_hubs_and_from_the_lead_stays_the_leads(hub, repo):  # noqa: F811
    t = await setup(hub, repo)
    k = await card(hub, t, "Lay the floor", "in_progress")
    for who, to in (("owner", E2), ("lead", E1)):
        r = await t.call(who, "POST", f"/v1/tasks/{k}/reassign", json={"assignee": to})
        assert r.status_code == 200, r.text
    assert (await notes(hub, E2, "task_reassigned"))[0][0] == "system"
    assert (await notes(hub, E1, "task_reassigned"))[-1][0] == LEAD
