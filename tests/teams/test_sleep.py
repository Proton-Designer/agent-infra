"""RM-6 step 1: who may sleep. One test per reason that keeps a member awake, and the practice lines and panel made from them."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from hub.agents import rename
from hub.teams import sleep
from tests.console.test_console import fake_probe, login
from tests.console.test_resource_panel import panel, picture, put
from tests.machines.test_machines import make

pytestmark = pytest.mark.asyncio


def iso(ago: float = 0) -> str:
    at = datetime.now(UTC) - timedelta(seconds=ago)
    return at.isoformat(timespec="milliseconds").replace("+00:00", "Z")


async def run(hub, sql: str, *args) -> None:
    async with hub.db.write() as c:
        await c.execute(sql, args)


async def why(hub, agent: str = "eng1") -> list[str]:
    return await sleep.hub_reasons(hub.db, agent, datetime.now(UTC))


async def two(hub):
    eng = await make(hub, "eng1", ["hub:read", "hub:send"])
    other = await make(hub, "other", ["hub:read", "hub:send"])
    return eng, other


async def dm(hub, headers, to: str) -> str:
    r = await hub.client.post(f"/v1/dm/{to}/messages", headers=headers, json={"body": "hello"})
    assert r.status_code in (200, 201), r.text
    return r.json()["id"]


async def goal(hub, status: str = "active") -> None:
    await run(
        hub,
        "INSERT INTO goals(id, title, status, created_at, updated_at) VALUES ('g1', 'goal', ?, ?, ?)",
        status,
        iso(),
        iso(),
    )


async def test_nothing_the_hub_knows_of_holds_a_new_member(hub):
    await two(hub)
    assert await why(hub) == []


async def test_always_on_is_the_agents_own_setting_else_its_teams(hub):
    await two(hub)
    await run(
        hub,
        "INSERT INTO teams(id, name, host, created_at, updated_at) VALUES ('t1', 'T', 'mini', ?, ?)",
        iso(),
        iso(),
    )
    await run(
        hub,
        "INSERT INTO team_members(team_id, agent_id, role_title, model, added_at) VALUES ('t1', 'eng1', 'E', 'sonnet', ?)",
        iso(),
    )
    assert await sleep.mode_of(hub.db, "eng1") == "sleeps"
    await sleep.set_mode(hub.db, "team", "t1", "always", "ayman")
    assert await why(hub) == ["it is set to always on"]
    await sleep.set_mode(hub.db, "agent", "eng1", "sleeps", "ayman")
    assert await why(hub) == []  # its own setting wins
    await sleep.set_mode(hub.db, "agent", "eng1", None, "ayman")
    assert await why(hub) == ["it is set to always on"]
    await run(
        hub,
        "INSERT INTO teams(id, name, host, created_at, updated_at) VALUES ('t0', 'U', 'mini', ?, ?)",
        iso(),
        iso(),
    )
    await run(
        hub,
        "INSERT INTO team_members(team_id, agent_id, role_title, model, added_at) VALUES ('t0', 'eng1', 'E', 'sonnet', ?)",
        iso(),
    )
    assert (
        await sleep.mode_of(hub.db, "eng1") == "always"
    )  # the other team's row, whichever comes first
    got = await sleep.setting(hub.db, "agent", "eng1")
    assert got is not None and got["inherited"] == "always"
    await sleep.set_mode(hub.db, "team", "t0", "sleeps", "ayman")
    assert await sleep.mode_of(hub.db, "eng1") == "always"
    with pytest.raises(ValueError):
        await sleep.set_mode(hub.db, "agent", "eng1", "never", "ayman")


async def test_the_first_values_are_jarvis_the_librarian_and_the_agent_hub_team(hub):
    rows = await hub.db.fetchall("SELECT kind, id, mode FROM sleep_settings ORDER BY kind, id")
    assert [(r["kind"], r["id"], r["mode"]) for r in rows] == [
        ("agent", "jarvis-mini", "always"),
        ("agent", "jarvis-orch", "always"),
        ("agent", "librarian", "always"),
        ("team", "agent-hub", "always"),
    ]


async def test_an_unread_message_holds_it(hub):
    eng, other = await two(hub)
    await dm(hub, other, "eng1")
    assert await why(hub) == ["it has an unread message"]
    r = await hub.client.post("/v1/inbox/read", headers=eng, json={"up_to_seq": 10**9})
    assert r.status_code == 200, r.text
    assert await why(hub) == []
    await dm(hub, eng, "other")  # what it said itself does not
    assert await why(hub) == []


async def test_an_open_question_to_the_owner_holds_it(hub):
    await two(hub)
    await run(
        hub,
        "INSERT INTO owner_asks(id, asker_id, question, options, default_option, deadline, created_at)"
        " VALUES ('a1', 'eng1', 'q', '[]', 'x', ?, ?)",
        iso(),
        iso(),
    )
    assert await why(hub) == ["a question it asked is still open"]
    await run(hub, "UPDATE owner_asks SET answered_at=?", iso())
    assert await why(hub) == []


async def test_an_open_question_about_a_directive_holds_it(hub):
    await two(hub)
    await goal(hub)
    await run(
        hub,
        "INSERT INTO goal_questions(id, goal_id, version, asked_by, questions, asked_at) VALUES ('q1', 'g1', 1, 'eng1', '[]', ?)",
        iso(),
    )
    assert await why(hub) == ["a question it asked is still open"]


async def test_a_directive_waiting_for_its_answer_holds_it(hub):
    await two(hub)
    await goal(hub)
    await run(
        hub,
        "INSERT INTO goal_deliveries(goal_id, version, agent_id, role, event, sender, body, created_at, sent_at)"
        " VALUES ('g1', 1, 'eng1', 'holder', 'new', 'ayman', 'b', ?, ?)",
        iso(),
        iso(),
    )
    assert await why(hub) == ["a directive waits for its answer"]
    await run(hub, "UPDATE goals SET status='done'")
    assert await why(hub) == []
    await run(hub, "UPDATE goals SET status='active'")
    await run(hub, "UPDATE goal_deliveries SET acked_at=?", iso())
    assert await why(hub) == []


async def test_a_card_it_is_really_working_on_holds_it(hub):
    eng, other = await two(hub)
    mid = await dm(hub, eng, "other")  # a card is a message
    await run(
        hub,
        "INSERT INTO tasks(message_id, state, assignee_id, updated_at, title) VALUES (?, 'working', 'eng1', ?, 'c')",
        mid,
        iso(),
    )
    assert await why(hub) == ["it is working on a card"]
    await run(
        hub,
        "INSERT INTO task_blockers(id, task_id, on_kind, on_id, reason, created_at) VALUES ('b1', ?, 'agent', 'other', 'r', ?)",
        mid,
        iso(),
    )
    assert await why(hub) == []  # waiting on someone is not working
    await run(hub, "UPDATE task_blockers SET resolved_at=?", iso())
    await run(hub, "UPDATE tasks SET updated_at=?", iso(4 * 3600))
    assert await why(hub) == []  # a card left at "working" for hours is forgotten, not worked on


async def test_a_card_waiting_for_its_verdict_holds_the_reviewer(hub):
    eng, other = await two(hub)
    mid = await dm(hub, eng, "other")  # a card is a message
    await run(
        hub,
        "INSERT INTO tasks(message_id, state, assignee_id, updated_at, title) VALUES (?, 'review', 'other', ?, 'c')",
        mid,
        iso(),
    )
    await run(
        hub,
        "INSERT INTO card_reviews(task_id, reviewer_id, requested_at) VALUES (?, 'eng1', ?)",
        mid,
        iso(),
    )
    assert await why(hub) == ["a card waits for its verdict"]
    await run(
        hub, "UPDATE card_reviews SET verdict='APPROVE', verdict_by='eng1', verdict_at=?", iso()
    )
    assert await why(hub) == []
    await run(
        hub,
        "INSERT INTO card_second_reviews(task_id, reviewer_id, requested_at) VALUES (?, 'eng1', ?)",
        mid,
        iso(),
    )
    assert await why(hub) == ["a card waits for its verdict"]  # the second seat too
    # an APPROVE cleared by new work: nobody has asked again, so the seat holds nobody
    await run(hub, "UPDATE card_second_reviews SET requested_at=''")
    assert await why(hub) == []


def member(agent: str = "eng1", why_: list[str] | None = None, quiet: int = 7200) -> dict:
    return {"agent": agent, "why": why_ or [], "quiet_s": quiet}


async def lines(hub) -> list[tuple]:
    rows = await hub.db.fetchall("SELECT agent_id, would, why FROM sleep_practice ORDER BY id")
    return [(r["agent_id"], r["would"], r["why"]) for r in rows]


async def test_a_report_writes_a_line_on_each_change_and_says_would_only_with_no_reason(hub):
    await two(hub)
    await put(hub, picture(members=[member(why_=["job", "talk", "new-code"])]))
    await put(hub, picture(members=[member(why_=["job", "talk", "new-code"])]))
    said = "it has a job queued or running; its conversation moved within the hour; new-code"
    assert await lines(hub) == [("eng1", 0, said)]
    await put(hub, picture(members=[member()]))
    assert (await lines(hub))[-1] == ("eng1", 1, "")
    now = datetime.now(UTC)
    assert [x["agent_id"] for x in await sleep.would_now(hub.db, now)] == ["eng1"]
    assert await sleep.would_now(hub.db, now + timedelta(hours=1)) == []  # an old line says nothing
    await sleep.set_mode(hub.db, "agent", "eng1", "always", "ayman")
    await put(hub, picture(members=[member()]))
    assert (await lines(hub))[-1] == ("eng1", 0, "it is set to always on")
    assert await sleep.would_now(hub.db, datetime.now(UTC)) == []


async def test_an_old_picture_or_none_writes_nothing(hub):
    await two(hub)
    await put(hub, picture(ago=600, members=[member()]))
    await put(hub, picture(members=[member()]))
    assert len(await lines(hub)) == 1
    await put(hub)  # a report without a picture: the one kept from before is not "now"
    await run(hub, "DELETE FROM sleep_practice")
    await put(hub)
    assert await lines(hub) == []


async def test_a_failure_of_the_practice_log_does_not_cost_the_report(hub, monkeypatch):
    async def broken(*a):
        raise RuntimeError("no")

    monkeypatch.setattr(sleep, "note", broken)
    await put(hub, picture(members=[member()]))  # asserts 200


async def test_the_panel_says_who_would_sleep(hub):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    await two(hub)
    await put(hub, picture(members=[member(), member("other", ["typed"])]))
    h = await panel(c)
    assert "Would sleep: eng1 (quiet 2 h)." in h and "Would sleep: other" not in h


async def test_the_setting_is_the_owners_to_change(hub):
    hub.app.state.console_probe = fake_probe()
    eng, _ = await two(hub)
    c = await login(hub)
    h = (await c.get("/dashboard/sleep/agent/eng1")).text
    assert "Like the default: sleeps when idle" in h and "nothing is put to sleep" in h
    page = (await c.get("/dashboard/agents/eng1/drawer")).text
    assert "/dashboard/sleep/agent/eng1" in page
    r = await c.post("/dashboard/sleep/agent/eng1", data={"mode": "always"})
    assert r.status_code == 403, "not sent by the page itself: no change"
    assert await sleep.own(hub.db, "agent", "eng1") is None
    htmx = {"HX-Request": "true"}
    r = await c.post("/dashboard/sleep/agent/eng1", data={"mode": "always"}, headers=htmx)
    assert r.status_code == 200 and "Saved." in r.text, r.text
    assert await sleep.own(hub.db, "agent", "eng1") == "always"
    assert (await c.get("/dashboard/sleep/agent/nobody")).status_code == 404
    assert (await c.get("/dashboard/sleep/room/eng1")).status_code == 404
    assert (await hub.client.get("/dashboard/sleep/agent/eng1", headers=eng)).status_code != 200


async def test_a_renamed_agent_keeps_its_own_setting(hub):
    await make(hub, "oldchat", ["hub:read"], kind="claude_app", tier="public")
    await sleep.set_mode(hub.db, "agent", "oldchat", "always", "ayman")
    await sleep.set_mode(hub.db, "team", "oldchat", "always", "ayman")  # a team of the same name
    await rename.rename(hub.db, "ayman", "oldchat", "newchat")
    assert await sleep.own(hub.db, "agent", "newchat") == "always"
    assert await sleep.own(hub.db, "agent", "oldchat") is None
    assert await sleep.own(hub.db, "team", "oldchat") == "always"
