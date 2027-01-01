# ruff: noqa: F811
"""RM-6 step 2, part A: which unread message opens a sleeping member, one test per rule, first match wins."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from hub.delivery import queue, unread
from hub.teams import sleep, truth, wake_rules
from tests.teams.conftest import hub, make_team  # noqa: F401

E1, LEAD = "kg2-engineer-1", "kg2-lead-1"


async def caught_up(hub) -> None:
    async with hub.db.write() as c:
        await c.execute("UPDATE members SET last_read_seq=(SELECT COALESCE(MAX(seq), 0) FROM messages) WHERE agent_id=?", (E1,))  # fmt: skip


async def asleep(hub, team) -> None:
    await caught_up(hub)
    r = await team.call("owner", "PUT", f"/v1/sleepers/{E1}", json={"asleep": True, "host": "mini"})
    assert r.status_code == 200, r.text


async def why(team) -> str | None:
    r = await team.call("director", "GET", "/v1/sleepers?host=mini")
    assert r.status_code == 200, r.text
    (me,) = r.json()["sleepers"]
    assert me["agent"] == E1
    return me["wake"]


async def dm(team, who: str, body: str, to: str = E1, **more) -> dict:
    r = await team.call(who, "POST", f"/v1/dm/{to}/messages", json={"body": body, **more})
    assert r.status_code == 201, r.text
    return r.json()


async def room(team, who: str, body: str, **more) -> dict:
    r = await team.call(who, "POST", "/v1/rooms/team-kg2/messages", json={"body": body, **more})
    assert r.status_code == 201, r.text
    return r.json()


async def add(team, title: str, **more) -> str:
    r = await team.call("lead", "POST", "/v1/teams/kg2/tasks", json={"title": title, **more})
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def put(team, who: str, card: str, **body) -> None:
    r = await team.call(who, "PUT", f"/v1/tasks/{card}/stage", json=body)
    assert r.status_code == 200, r.text


async def verdict(team, card: str, said: str) -> None:
    body = {"verdict": said, "note": "read"}
    r = await team.call("lead", "POST", f"/v1/tasks/{card}/verdict", json=body)
    assert r.status_code == 200, r.text


async def test_anything_from_ayman_opens_it_and_comes_before_every_other_reason(hub):
    team = await make_team(hub)
    await asleep(hub, team)
    assert await why(team) is None
    await dm(team, "lead", "look now", now=True)
    assert await why(team) == wake_rules.NOW
    await dm(team, "owner", "hello")
    assert await why(team) == wake_rules.FROM_AYMAN


async def test_a_task_a_review_and_a_task_sent_back_open_it_an_approval_does_not(hub, monkeypatch):
    monkeypatch.setattr(truth, "ON", True)  # reviews on the card
    team = await make_team(hub)
    mine = await add(team, "mine", assignee=E1)
    theirs = await add(team, "theirs", assignee="kg2-engineer-2")
    await put(team, "e1", mine, stage="in_progress")
    await put(team, "e1", mine, stage="review", reviewer=LEAD)
    await asleep(hub, team)
    await add(team, "a new one", assignee=E1)
    assert await why(team) == wake_rules.TASK
    await caught_up(hub)
    await put(team, "e2", theirs, stage="in_progress")
    await put(team, "e2", theirs, stage="review", reviewer=E1)
    assert await why(team) == wake_rules.TASK
    await caught_up(hub)
    await verdict(team, mine, "APPROVE")
    assert await why(team) is None, "only its release is left: nothing for the author to do"
    await put(team, "e1", mine, stage="in_progress")
    await put(team, "e1", mine, stage="review", reviewer=LEAD)
    await caught_up(hub)
    await verdict(team, mine, "CHANGES")
    assert await why(team) == wake_rules.TASK


async def test_the_answer_to_its_own_question_opens_it(hub):
    team = await make_team(hub)
    await dm(team, "e1", "which branch?", to=LEAD)
    asked = await room(team, "e1", "who knows the port?")
    await asleep(hub, team)
    await dm(team, "lead", "main")
    assert await why(team) == wake_rules.ANSWER
    await caught_up(hub)
    await room(team, "lead", "8700", thread_root=asked["id"])
    assert await why(team) == wake_rules.ANSWER
    await caught_up(hub)
    await dm(team, "e2", "done with mine")  # it asked e2 nothing
    assert await why(team) is None


async def test_its_card_coming_free_opens_it(hub):
    team = await make_team(hub)
    card = await add(team, "waits", assignee=E1)
    await put(team, "e1", card, stage="in_progress")
    r = await team.call("e1", "POST", f"/v1/tasks/{card}/block", json={"on_kind": "agent", "on_id": LEAD, "reason": "a key"})  # fmt: skip
    assert r.status_code == 200, r.text
    await asleep(hub, team)
    assert await why(team) is None
    r = await team.call("lead", "POST", f"/v1/tasks/{card}/unblock", json={"note": "there"})
    assert r.status_code == 200, r.text
    assert await why(team) == wake_rules.UNBLOCKED
    await caught_up(hub)  # the wait that ended says so itself, with or without its message
    assert await why(team) == wake_rules.UNBLOCKED


async def test_a_room_post_without_its_name_a_copy_and_a_task_update_never_open_it(hub):
    team = await make_team(hub)
    other = await add(team, "not its card", assignee="kg2-engineer-2")
    await asleep(hub, team)
    await room(team, "lead", "who can take this?")
    await room(team, "lead", "for your information?", mentions=[LEAD], cc=[E1])
    await put(team, "e2", other, stage="in_progress", note="started")
    assert await why(team) is None
    later = datetime.now(UTC) + timedelta(hours=2)
    assert await wake_rules.why_wake(hub.db, E1, later) is None


async def test_now_opens_it_and_the_sender_is_told_how_when_it_did_not(hub):
    team = await make_team(hub)
    await asleep(hub, team)
    quiet = await dm(team, "lead", "read this when you are up")
    assert quiet["delivery"]["state"] == "asleep" and quiet["delivery"]["note"] == queue.ASLEEP_NOTE
    assert await why(team) is None
    loud = await dm(team, "lead", "this one cannot wait", now=True)
    assert loud["delivery"]["note"] == queue.ASLEEP_WAKES
    assert await why(team) == wake_rules.NOW


async def test_now_to_a_sleeper_is_four_an_hour_and_to_one_who_is_up_costs_nothing(hub):
    team = await make_team(hub)
    for n in range(6):  # nobody sleeps: a DM rings at once anyway
        assert "now_capped" not in await dm(team, "lead", f"awake {n}", now=True)
    await asleep(hub, team)
    for n in range(4):
        assert "now_capped" not in await dm(team, "lead", f"n{n}", now=True), n
    await caught_up(hub)
    assert (await dm(team, "lead", "a fifth", now=True))["now_capped"] is True
    assert await why(team) is None


async def test_a_question_left_an_hour_opens_it_once(hub):
    team = await make_team(hub)
    await asleep(hub, team)
    await dm(team, "lead", "can you look at this tomorrow?")
    await dm(team, "e2", "fyi, nothing asked")
    now = datetime.now(UTC)
    for minutes, want in ((0, None), (59, None), (61, wake_rules.WAITED)):
        at = now + timedelta(minutes=minutes)
        assert await wake_rules.why_wake(hub.db, E1, at) == want, minutes
    await caught_up(hub)  # it was opened and read everything in one go
    assert await wake_rules.why_wake(hub.db, E1, now + timedelta(hours=5)) is None


async def test_a_reason_it_was_not_opened_for_is_alarmed_like_any_unread_one(hub):
    team = await make_team(hub)
    await asleep(hub, team)
    agent = await hub.db.fetchone("SELECT id, wake FROM agents WHERE id=?", (E1,))
    limit = 900

    async def held(minutes: int) -> bool:
        at = datetime.now(UTC) + timedelta(minutes=minutes)
        return await unread._held(hub.db, agent, at, "UTC", limit)

    await dm(team, "lead", "read this when you are up")
    assert await held(600), "nothing opens it: nobody waits, nothing is said"
    await dm(team, "lead", "this one cannot wait", now=True)
    assert await held(5), "its host has the limit to open it"
    assert not await held(16)
    assert "asleep and was not opened" in await unread.cause(hub.db, agent, "")


async def test_only_a_supervisor_asks_who_sleeps(hub):
    team = await make_team(hub)
    for who in ("e1", "lead", "outsider"):
        assert (await team.call(who, "GET", "/v1/sleepers?host=mini")).status_code == 403, who
    r = await team.call("director", "GET", "/v1/sleepers?host=elsewhere")
    assert r.json() == {"sleepers": []}


async def test_who_says_now_far_more_than_others_has_its_lead_told_once_a_day(hub):
    team = await make_team(hub)

    async def loud(who: str, sender: str, n: int) -> None:
        for i in range(n):
            await room(team, who, f"{sender} {i}")
        async with hub.db.write() as c:  # as if each had been sent with "now"
            await c.execute("UPDATE messages SET ring_now=1 WHERE sender_id=?", (sender,))

    async def told() -> list[str]:
        sql = "SELECT body FROM messages WHERE json_extract(data,'$.kind')='team_loud_now'"
        return [r["body"] for r in await hub.db.fetchall(sql)]

    await loud("e2", "kg2-engineer-2", 4)
    await loud("e1", E1, 11)
    assert await sleep.tell_loud(hub.db, hub.app.state) == [], "not three times the others"
    await loud("e1", E1, 2)
    assert await sleep.tell_loud(hub.db, hub.app.state) == [E1]
    assert await sleep.tell_loud(hub.db, hub.app.state) == []  # once a day
    (said,) = await told()
    assert E1 in said and "13 times" in said
