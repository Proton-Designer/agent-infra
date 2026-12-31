"""NIGHT-20: a note the hub words itself never goes out under Ayman's name. Words he typed still do."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from hub.delivery import ladder
from hub.teams import blockers
from tests.delivery.conftest import add_message, hub  # noqa: F401
from tests.delivery.test_ladder import dm
from tests.teams import test_directive_reports as reported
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


async def on_ladder(hub, to: str, kind: str) -> list[tuple[str, bool]]:  # noqa: F811
    """(sender, still climbing) of the reminders opened for `to` by notes of this kind."""
    await ladder.sweep(hub.db, datetime.now(UTC) + timedelta(seconds=1))
    rows = await hub.db.fetchall(
        "SELECT i.sender_id, i.done_at FROM ladder_items i JOIN messages m ON m.seq=i.seq WHERE i.agent_id=?"
        " AND json_extract(m.data,'$.kind')=? ORDER BY i.seq",
        (to, kind),
    )
    return [(r["sender_id"], r["done_at"] is None) for r in rows]


async def started(hub, repo):  # noqa: F811
    t = await setup(hub, repo)
    await ladder.sweep(hub.db)  # the cursor starts here
    return t


async def test_a_bare_send_back_from_him_is_repeated_until_the_card_is_finished(hub, repo):  # noqa: F811
    t = await started(hub, repo)
    k = await card(hub, t, "Lay the floor", "review")
    assert (await move(t, "owner", k, "in_progress")).status_code == 200
    assert await on_ladder(hub, E1, "task_sent_back") == [("system", True)]
    assert (await move(t, "owner", k, "complete")).status_code == 200
    assert await on_ladder(hub, E1, "task_sent_back") == [("system", False)]


async def test_a_card_finished_before_the_first_look_rings_nobody(hub, repo):  # noqa: F811
    t = await started(hub, repo)
    k = await card(hub, t, "Lay the floor", "review")
    assert (await move(t, "owner", k, "in_progress")).status_code == 200
    assert (await move(t, "owner", k, "complete")).status_code == 200
    assert await on_ladder(hub, E1, "task_sent_back") == []


async def test_a_review_request_and_yours_now_climb_only_for_whose_turn_it_is(hub, repo):  # noqa: F811
    t = await started(hub, repo)
    k = await card(hub, t, "Lay the floor", "in_progress")
    # handed to e2, then back: e2's "yours now" is over, and "no longer yours" asks nothing
    for to in (E2, E1):
        r = await t.call("owner", "POST", f"/v1/tasks/{k}/reassign", json={"assignee": to})
        assert r.status_code == 200, r.text
        if to == E2:
            assert await on_ladder(hub, E2, "task_reassigned") == [("system", True)]
    assert await on_ladder(hub, E2, "task_reassigned") == [("system", False)]
    assert await on_ladder(hub, E1, "task_reassigned") == [("system", True)]
    assert (await move(t, "owner", k, "review", reviewer=E2)).status_code == 200
    assert await on_ladder(hub, E2, "task_review") == [("system", True)]
    assert await on_ladder(hub, E1, "task_reassigned") == [("system", False)]


async def test_an_accepted_report_is_not_repeated(hub):  # noqa: F811
    t = await reported.setup(hub)
    await ladder.sweep(hub.db)
    d = await reported.directive(t)
    claim = {"version": d["version"], "summary": "done", "items": [{"criterion": "tests pass", "met": True, "evidence": "12 passed @abc123"}]}  # fmt: skip
    base = f"/v1/directives/{d['id']}"
    rid = (await t.call("lead", "POST", f"{base}/reports", json=claim)).json()["report_id"]
    r = await t.call("owner", "POST", f"{base}/reports/{rid}/decision", json={"accept": True})
    assert r.status_code == 200, r.text
    assert [s for s, _ in await notes(hub, LEAD, "decision")] == ["system"]
    assert await on_ladder(hub, LEAD, "decision") == []


async def test_an_agent_that_writes_such_a_kind_gains_nothing(hub, repo):  # noqa: F811
    t = await started(hub, repo)
    k = await card(hub, t, "Lay the floor", "in_progress")
    data = json.dumps({"kind": "task_reassigned", "task_id": k})
    _, seq = await add_message(hub, E2, room=await dm(hub, E2, E1), kind="status", body="look")
    async with hub.db.write() as c:
        await c.execute("UPDATE messages SET data=? WHERE seq=?", (data, seq))
    assert await on_ladder(hub, E1, "task_reassigned") == []
