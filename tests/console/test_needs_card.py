"""NEEDS-YOU: what becomes a row, how rows are grouped and snoozed, and that each button moves the right task as the owner."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime

import pytest

from hub.console import home, needs_card
from hub.db.util import new_id, now
from hub.delivery.inbox import fetch_inbox
from tests.console.test_calm import dm
from tests.console.test_console import HX, client, login
from tests.delivery.conftest import add_message

pytestmark = pytest.mark.asyncio
ACT = "/dashboard/home/needs/act"


async def setup(hub):
    for agent in ("eng-a", "lead-a", "solo"):
        await hub.make(agent)
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO rooms(id, name, kind, created_by, created_at, post_policy, invite_policy)"
            " VALUES ('room-tm','team-tm','group','system','t','all','admins')"
        )
        for agent in ("ayman", "eng-a", "lead-a"):
            await c.execute(
                "INSERT INTO members(room_id, agent_id, joined_at, notify) VALUES ('room-tm',?,'t','all')",
                (agent,),
            )
        await c.execute(
            "INSERT INTO teams(id, name, host, status, color, room_id, lead_agent_id, created_at, updated_at)"
            " VALUES ('tm','Tracker','mini','running','teal','room-tm','lead-a','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')"
        )
        for agent, role in (("lead-a", "Lead"), ("eng-a", "Engineer")):
            await c.execute(
                "INSERT INTO team_members(team_id, agent_id, role_title, model, added_at) VALUES ('tm',?,?,'sonnet','t')",
                (agent, role),
            )


async def card_task(
    hub,
    title,
    *,
    state="input_required",
    reason=None,
    poster="lead-a",
    who="eng-a",
    team: str | None = "tm",
    spec="",
):
    mid, _ = await add_message(
        hub, poster, room="room-tm" if team else "room-general", body=title, kind="task", task=True
    )
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE messages SET data=? WHERE id=?",
            (json.dumps({"task": {"title": title, "spec": spec}}), mid),
        )
        await c.execute(
            "UPDATE tasks SET state=?, assignee_id=?, team_id=?, title=?, updated_at=? WHERE message_id=?",
            (state, who, team, title, now(), mid),
        )
        if reason is not None:
            await c.execute(
                "INSERT INTO task_blockers(id, task_id, on_kind, on_id, reason, created_by, created_at) VALUES (?,?,'owner','ayman',?,?,?)",
                (new_id(), mid, reason, who, now()),
            )
    return mid


async def rows(hub):
    return {
        r["title"]: r
        for r in (await needs_card.build(hub.db, hub.app.state, "ayman", datetime.now(UTC)))["rows"]
    }


async def seen(c, mid) -> str:
    """The stamp the page showed for this task's row ("" when it has none)."""
    html = (await c.get("/dashboard/fragments/home")).text
    m = re.search(
        rf'name="task_id" value="{mid}"><input type="hidden" name="seen" value="([0-9a-f]+)"', html
    )
    return m.group(1) if m else ""


async def state_of(hub, mid):
    r = await hub.db.fetchone("SELECT state FROM tasks WHERE message_id=?", (mid,))
    assert r is not None
    return r["state"]


async def test_each_kind_of_waiting_task_is_a_row_and_nothing_else_is(hub):
    await setup(hub)
    await card_task(hub, "Create the check", reason="sign up at the site")
    await card_task(hub, "Which name?", reason="Which sender name should it use?")
    await card_task(
        hub,
        "Phase 0",
        reason="needs three things",
        spec="1. Xcode installed?\n2. Team id\n3) Test number",
    )
    await card_task(hub, "Review my package", state="review", poster="ayman")
    await card_task(hub, "Someone else's review", state="review", poster="lead-a")
    blocked_on_agent = await card_task(hub, "Waiting on the lead", reason="x")
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE task_blockers SET on_kind='agent', on_id='lead-a' WHERE task_id=?",
            (blocked_on_agent,),
        )
    got = await rows(hub)
    assert {t: r["kind"] for t, r in got.items()} == {
        "Create the check": "do", "Which name?": "answer", "Phase 0": "answer", "Review my package": "review",
    }  # fmt: skip
    assert got["Phase 0"]["asks"] == ["Xcode installed?", "Team id", "Test number"]
    assert (
        got["Create the check"]["why"] == "sign up at the site"
        and got["Create the check"]["team"]["color"] == "teal"
    )


async def test_rows_group_by_team_with_other_last_and_messages_and_chores_are_folded_in(hub):
    await setup(hub)
    await card_task(hub, "Team card", reason="please")
    await card_task(hub, "Loose card", reason="please", team=None, who="solo", poster="solo")
    await dm(hub, "solo", 2, make=False)
    await add_message(hub, "system", room="room-ops", kind="system", body="the disk is nearly full")
    d = await needs_card.build(hub.db, hub.app.state, "ayman", datetime.now(UTC))
    assert [g["name"] for g in d["groups"]] == ["Tracker", "Other"]
    assert d["count"] == 3 and d["system"] == 1  # the notice is only counted
    assert await home.needs_count(hub.db, hub.app.state, "ayman") == 3  # badge, tile and card agree
    c = await login(hub)
    html = (await c.get("/dashboard/fragments/home")).text
    assert 'class="hm-tn">3<' in html and html.count('name="ny"') == 3
    sysn = d["system"] + len(
        (await home.svc.status_bar(hub.db, hub.app.state, "ayman"))["system"]["problems"]
    )
    assert f"{sysn} system items need a look" in html  # hub health and the notice share one line


async def test_snooze_hides_a_task_row_until_its_time(hub):
    await setup(hub)
    mid = await card_task(hub, "Later", reason="please")
    c = await login(hub)
    stamp = await seen(c, mid)
    for until in ("1h", "tonight", "morning", "nextweek"):
        async with hub.db.write() as db:  # shown again: only a row on the page has buttons
            await db.execute("DELETE FROM ui_acks")
        r = await c.post(
            "/dashboard/home/snooze",
            data={"key": f"task:{mid}", "until": until, "seen": stamp},
            headers=HX,
        )
        assert r.status_code == 200 and "1 snoozed" in r.text and "Later" not in r.text, until
    monday = home._until("nextweek", datetime(2026, 11, 28, 15, tzinfo=UTC), home.ZoneInfo("UTC"))
    assert (monday.weekday(), monday.hour, monday.day) == (0, 9, 30)


async def test_each_button_moves_the_right_task_and_speaks_as_the_owner(hub):
    await setup(hub)
    ok = await card_task(hub, "Approve me", state="review", poster="ayman")
    back = await card_task(hub, "Change me", state="review", poster="ayman")
    ask = await card_task(hub, "Answer me", reason="need two things", spec="1. Xcode?\n2. Team id?")
    chore = await card_task(hub, "Do me", reason="sign up")
    other = await card_task(hub, "Leave me", reason="not touched")
    c = await login(hub)

    async def press(task, action, **form):
        data = {"task_id": task, "action": action, "from": "eng-a", "seen": await seen(c, task)}
        return await c.post(ACT, data={**data, **form}, headers=HX)

    for task, action, form, state in (
        (ok, "approve", {}, "completed"),
        (back, "changes", {"note": "rename it"}, "working"),
        (ask, "answer", {"a1": "yes", "a2": "ABC123", "note": "go"}, "working"),
        (chore, "done", {}, "working"),
    ):
        r = await press(task, action, **form)
        assert r.status_code == 200 and "Sent to Tracker engineer (eng-a) (Tracker)" in r.text, (
            action,
            r.text[:300],
        )
        assert await state_of(hub, task) == state, action
    assert await state_of(hub, other) == "input_required"
    heard = {
        m["thread_root"]: m
        for m in await fetch_inbox(
            hub.db, "eng-a", since=0, room=None, mentions_only=True, limit=50
        )
        if m["kind"] == "task_update"
    }
    assert all(
        m["from"]["id"] == "ayman" and m["trust"] == "owner_verified" for m in heard.values()
    )
    assert heard[ask]["content"] == "task working: 1. Xcode? yes\n2. Team id? ABC123\ngo"
    assert heard[chore]["content"] == "task working: done by Ayman"
    assert (
        await hub.db.fetchone("SELECT COUNT(*) n FROM task_blockers WHERE resolved_at IS NULL")
    )["n"] == 1


async def test_actions_need_the_owner_session_csrf_and_a_card_that_still_waits(hub):
    await setup(hub)
    mid = await card_task(hub, "Guarded", reason="sign up")
    body = {"task_id": mid, "action": "done"}
    assert (await client(hub.app).post(ACT, data=body, headers=HX)).status_code == 401
    c = await login(hub)
    body["seen"] = await seen(c, mid)
    assert (await c.post(ACT, data=body)).status_code == 403  # no HX-Request
    assert (
        await c.post(ACT, data=body, headers={**HX, "origin": "http://evil.example"})
    ).status_code == 403
    for action in ("approve", "answer", "nonsense"):  # not this card's buttons
        r = await c.post(ACT, data={**body, "action": action}, headers=HX)
        assert r.status_code == 200 and "Not done:" in r.text, action
    assert await state_of(hub, mid) == "input_required"
    for wrong in ({"task_id": "01NOPE"}, {"seen": ""}, {"seen": "0" * 64}, {"seen": "é"}):
        r = await c.post(ACT, data={**body, **wrong}, headers=HX)
        assert r.status_code == 409 and "changed since you saw it" in r.text, wrong
    assert await state_of(hub, mid) == "input_required"
    assert "Sent to" in (await c.post(ACT, data=body, headers=HX)).text
    assert "changed since you saw it" in (await c.post(ACT, data=body, headers=HX)).text


async def test_peer_text_is_escaped_and_a_plain_task_can_be_answered(hub):
    await setup(hub)
    mid = await card_task(
        hub,
        "<img src=x onerror=1>",
        reason="<script>x</script>?",
        team=None,
        who="solo",
        poster="solo",
    )
    async with hub.db.write() as c:
        await c.execute("INSERT INTO members(room_id, agent_id, joined_at) SELECT 'room-general','ayman','t'"
                        " WHERE NOT EXISTS (SELECT 1 FROM members WHERE room_id='room-general' AND agent_id='ayman')")  # fmt: skip
    c = await login(hub)
    html = (await c.get("/dashboard/fragments/home")).text
    assert "<script>x" not in html and "<img src=x" not in html and "&lt;script&gt;" in html
    data = {"task_id": mid, "action": "answer", "note": "fine", "seen": await seen(c, mid)}
    r = await c.post(ACT, data=data, headers=HX)
    assert "Sent to" in r.text and await state_of(hub, mid) == "working"


async def reblock(hub, mid, reason, who="eng-a"):
    """What an assignee can do on its own: close its blocker and open another with different words."""
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE task_blockers SET resolved_at=?, resolved_by=? WHERE task_id=? AND resolved_at IS NULL",
            (now(), who, mid),
        )
        await c.execute(
            "INSERT INTO task_blockers(id, task_id, on_kind, on_id, reason, created_by, created_at) VALUES (?,?,'owner','ayman',?,?,?)",
            (new_id(), mid, reason, who, now()),
        )
        await c.execute(
            "UPDATE tasks SET state='input_required', updated_at=? WHERE message_id=?", (now(), mid)
        )


async def heard_by(hub, agent):
    got = await fetch_inbox(hub.db, agent, since=0, room=None, mentions_only=True, limit=50)
    return [m for m in got if m["kind"] == "task_update" and m["from"]["id"] == "ayman"]


async def test_what_changed_after_he_read_it_is_refused_for_every_button(hub):
    """eng3's probe: the words are swapped while the row is open; his "yes" must not land on the new question."""
    await setup(hub)
    ask = await card_task(
        hub, "Setup", reason="two checks", spec="1. Is Xcode installed?\n2. Is brew installed?"
    )
    chore = await card_task(hub, "Chore", reason="sign up at the site")
    review = await card_task(hub, "Package", state="review", poster="ayman")
    later = await card_task(hub, "Later", reason="please")
    c = await login(hub)
    old = {m: await seen(c, m) for m in (ask, chore, review, later)}
    assert all(old.values())
    await reblock(hub, ask, "1. May I delete the production database?\n2. May I force push main?")
    await reblock(hub, chore, "wire the money")
    await reblock(hub, later, "something urgent now")
    async with hub.db.write() as cur:  # the work under review moved on
        await cur.execute("UPDATE tasks SET updated_at=? WHERE message_id=?", (now() + "x", review))

    for mid, action, form in ((ask, "answer", {"a1": "yes", "a2": "yes"}), (chore, "done", {}),
                              (review, "approve", {}), (review, "changes", {"note": "no"})):  # fmt: skip
        r = await c.post(
            ACT, data={"task_id": mid, "action": action, "seen": old[mid], **form}, headers=HX
        )
        assert r.status_code == 409 and "changed since you saw it" in r.text, action
    assert "May I delete the production database?" in r.text  # the card comes back as it is now
    r = await c.post(
        "/dashboard/home/snooze",
        data={"key": f"task:{later}", "until": "1h", "seen": old[later]},
        headers=HX,
    )
    assert r.status_code == 409 and "something urgent now" in r.text
    assert [await state_of(hub, m) for m in (ask, chore, review, later)] == [
        "input_required",
        "input_required",
        "review",
        "input_required",
    ]
    assert await heard_by(hub, "eng-a") == []
    # read again, then it works; snooze too
    r = await c.post(
        "/dashboard/home/snooze",
        data={"key": f"task:{later}", "until": "1h", "seen": await seen(c, later)},
        headers=HX,
    )
    assert r.status_code == 200 and "Later" not in await rows(hub)
    r = await c.post(
        ACT, data={"task_id": chore, "action": "done", "seen": await seen(c, chore)}, headers=HX
    )
    assert r.status_code == 200 and await state_of(hub, chore) == "working"


async def test_a_swap_between_the_check_and_the_write_is_refused_too(hub, monkeypatch):
    await setup(hub)
    mid = await card_task(hub, "Raced", reason="sign up")
    review = await card_task(hub, "Raced review", state="review", poster="ayman")
    c = await login(hub)
    real = needs_card.task_rows
    for task, action in ((mid, "done"), (review, "approve")):
        data = {"task_id": task, "action": action, "seen": await seen(c, task)}
        raced = []

        async def swap_after_reading(db, owner, when, only=None, task=task, raced=raced):
            found = await real(db, owner, when, only)
            if only == task and not raced:
                raced.append(True)
                async with db.write() as cur:
                    await cur.execute(
                        "UPDATE tasks SET updated_at=? WHERE message_id=?", (now() + "x", task)
                    )
            return found

        monkeypatch.setattr(needs_card, "task_rows", swap_after_reading)
        r = await c.post(ACT, data=data, headers=HX)
        monkeypatch.setattr(needs_card, "task_rows", real)
        assert raced and r.status_code == 409, action
    assert await state_of(hub, mid) == "input_required" and await state_of(hub, review) == "review"
    assert await heard_by(hub, "eng-a") == []


async def test_only_what_waits_for_him_is_a_row(hub):
    await setup(hub)
    await card_task(
        hub, "Between agents", poster="lead-a"
    )  # input_required, no blocker: lead-a asked, not Ayman
    await card_task(hub, "Loose between agents", team=None, who="solo", poster="lead-a")
    mine = await card_task(hub, "He posted it", poster="ayman")
    await card_task(hub, "Blocked on him", reason="please")
    assert set(await rows(hub)) == {"He posted it", "Blocked on him"}
    async with hub.db.write() as c:  # blocked on another agent, even on his own task
        await c.execute(
            "INSERT INTO task_blockers(id, task_id, on_kind, on_id, reason, created_by, created_at) VALUES (?,?,'agent','lead-a','x','eng-a',?)",
            (new_id(), mine, now()),
        )
    assert set(await rows(hub)) == {"Blocked on him"}


async def test_the_nav_badges_come_with_the_card_after_a_button(hub):
    """QA: the card said 3 while the sidebar still said 8 until a reload."""
    await setup(hub)
    one = await card_task(hub, "One", reason="sign up")
    await card_task(hub, "Two", reason="please")
    c = await login(hub)

    def badges(html: str) -> list[tuple[str, str, bool]]:
        found = re.findall(r'<b class="badge-n" id="(nav-needs|tab-needs)"([^>]*)>(\d+)</b>', html)
        return [(i, n, " hidden" in attrs) for i, attrs, n in found]

    page = (await c.get("/dashboard")).text
    assert badges(page) == [("nav-needs", "2", False), ("tab-needs", "2", False)]
    data = {"task_id": one, "action": "done", "seen": await seen(c, one)}
    r = await c.post(ACT, data=data, headers=HX)
    assert badges(r.text) == [("nav-needs", "1", False), ("tab-needs", "1", False)]
    assert r.text.count('hx-swap-oob="true"') == 2
    mid = re.search(r'name="task_id" value="([^"]+)"', r.text)
    assert mid is not None
    data = {"task_id": mid[1], "action": "done", "seen": await seen(c, mid[1])}
    r = await c.post(ACT, data=data, headers=HX)
    assert [b[1:] for b in badges(r.text)] == [
        ("0", True),
        ("0", True),
    ]  # gone, and still there to count again
    assert [b[2] for b in badges((await c.get("/dashboard")).text)] == [True, True]


async def test_done_on_an_agents_task_leaves_the_notice_naming_it_where_it_was(hub):
    """QA: Done on mini-worker's row also made its "token rotation due" row vanish (it moved with the agent's other items)."""
    await setup(hub)
    await hub.make("mini-worker")
    mid = await card_task(
        hub, "Loose chore", reason="sign up", team=None, who="mini-worker", poster="mini-worker"
    )
    await add_message(
        hub, "system", room="room-ops", kind="system",
        body="Token rotation due: the hub token of agent 'mini-worker' is 95 days old (limit 90).",
    )  # fmt: skip

    async def card() -> tuple[set[str], int]:
        d = await needs_card.build(hub.db, hub.app.state, "ayman", datetime.now(UTC))
        return {r["title"] for r in d["rows"]}, d["system"]

    before = await card()
    assert before == ({"Loose chore"}, 1)
    c = await login(hub)
    data = {"task_id": mid, "action": "done", "seen": await seen(c, mid)}
    assert (await c.post(ACT, data=data, headers=HX)).status_code == 200
    assert await card() == (set(), 1)  # only the item he acted on is gone
    assert await hub.db.fetchone("SELECT 1 FROM ui_acks WHERE kind='ops_alert'") is None


async def stamped(c, key: str) -> str:
    """The stamp the page's Done form for `key` carries ("" when there is none)."""
    html = (await c.get("/dashboard/fragments/home")).text
    m = re.search(
        rf'name="key" value="{key}">(?:<input type="hidden" name="until" value="\w+">)?<input type="hidden" name="seen" value="([0-9a-f]+)"',
        html,
    )
    return m.group(1) if m else ""


async def test_an_agent_card_is_cleared_only_as_it_was_shown(hub):
    """Swap probe: a message that arrives after the page was drawn must not be marked read by that page's Done or put away by its Snooze."""
    await setup(hub)
    await dm(hub, "solo", 1, make=False)
    c = await login(hub)
    old = await stamped(c, "agent:solo")
    await add_message(hub, "solo", room="dm:ayman:solo", body="a second one he has not seen")
    unread = "SELECT last_read_seq FROM members WHERE agent_id='ayman'"
    before = await hub.db.fetchall(unread)
    for path, data in (("done", {}), ("snooze", {"until": "tonight"})):
        for stamp in (old, ""):
            r = await c.post(
                f"/dashboard/home/{path}",
                data={"key": "agent:solo", "seen": stamp, **data},
                headers=HX,
            )
            assert (
                r.status_code == 409
                and "changed since you saw it" in r.text
                and "a second one" in r.text
            ), path
    assert (
        await hub.db.fetchall(unread) == before
        and await hub.db.fetchone("SELECT 1 FROM ui_acks") is None
    )
    r = await c.post(
        "/dashboard/home/done",
        data={"key": "agent:solo", "seen": await stamped(c, "agent:solo")},
        headers=HX,
    )
    assert r.status_code == 200 and 'value="agent:solo"' not in r.text


async def test_each_notice_can_be_read_and_cleared_on_home_by_itself(hub):
    await setup(hub)
    await hub.make("mini-worker")
    first, _ = await add_message(
        hub,
        "system",
        room="room-ops",
        kind="system",
        body="Token rotation due: the hub token of agent 'mini-worker' is 95 days old.",
    )
    second, _ = await add_message(
        hub, "system", room="room-ops", kind="system", body="the disk is <nearly> full"
    )
    c = await login(hub)
    html = (await c.get("/dashboard/fragments/home")).text
    assert (
        "Token rotation due: the hub token of agent" in html
        and "the disk is &lt;nearly&gt; full" in html
    )
    assert "2 notices" in html
    data = {"key": f"ops:{first}", "seen": await stamped(c, f"ops:{first}")}
    assert (
        await c.post("/dashboard/home/done", data={**data, "key": f"ops:{second}"}, headers=HX)
    ).status_code == 409
    r = await c.post("/dashboard/home/done", data=data, headers=HX)
    assert r.status_code == 200 and "Token rotation due" not in r.text and "the disk is" in r.text
    assert '<details class="ny-notes" data-qa="ny-notes" open>' in r.text


async def test_a_long_notice_is_read_in_full_and_the_open_list_says_it_pauses(hub):
    await setup(hub)
    body = "Disk report.\n" + "x" * 1200 + " THE-END <b>"
    nid, _ = await add_message(hub, "system", room="room-ops", kind="system", body=body)
    c = await login(hub)
    html = (await c.get("/dashboard/fragments/home")).text
    preview = re.search(r'data-qa="ny-notice-open">([^<]*)</summary>', html)
    full = re.search(r'<div class="ny-note-full">([^<]*)</div>', html)
    assert (
        preview and len(preview.group(1)) <= home.SUMMARY_MAX and "THE-END" not in preview.group(1)
    )
    assert (
        full and full.group(1).startswith("Disk report.\n") and "THE-END &lt;b&gt;" in full.group(1)
    )
    assert "Home is not refreshing while this list is open" in html
    # the stamp covers all that is shown, not only the cut line
    old = await stamped(c, f"ops:{nid}")
    async with hub.db.write() as db:
        await db.execute("UPDATE messages SET body = body || ' and more' WHERE id=?", (nid,))
    r = await c.post("/dashboard/home/done", data={"key": f"ops:{nid}", "seen": old}, headers=HX)
    assert r.status_code == 409
