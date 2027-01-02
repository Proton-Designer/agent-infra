# ruff: noqa: F811
"""The stored wait of a card (hub.teams.blockers, migration 075): what ends it by itself, that nothing ends a wait on Ayman but his own
answer, rings, a block during review, what happens when the one it waits for or its holder is gone, and that no path leaves it open."""

from __future__ import annotations

import asyncio
import re
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from hub.agents import service as agents
from hub.auth import scopes as sc
from hub.auth.deps import AuthContext
from hub.auth.tokens import in_seconds
from hub.console import home, needs_card
from hub.db import migrate as migrations
from hub.db.conn import Database
from hub.db.util import now
from hub.delivery import digest, reaper
from hub.gates import evidence
from hub.limits.manager import Limits
from hub.rooms.errors import HubError
from hub.teams import ask_owner, blockers, derive, forgotten, pipeline, sweep, truth
from tests.console.test_console import HX, login
from tests.delivery.conftest import hub  # noqa: F401
from tests.teams.test_card_lists import at_stage, block, move, stage_of
from tests.teams.test_card_truth_c import dms, put
from tests.teams.test_derive_parents import family
from tests.teams.test_parking import row
from tests.teams.test_truth import E1, card, repo, setup, state_of  # noqa: F401

LEAD, E2 = "kg2-lead-1", "kg2-engineer-2"
ME = AuthContext(E1, "claude_code", "local", "permanent", None, sc.ALL_SCOPES, "t")
AYMAN = AuthContext("ayman", "human", "owner", "permanent", None, sc.ALL_SCOPES, "t")


async def wait(t, k, kind, on, until=None, who="e1"):
    body = {"on_kind": kind, "on_id": on, "reason": "waits", "until": until}
    return await t.call(who, "POST", f"/v1/tasks/{k}/block", json=body)


async def told(hub, to: str, kind: str) -> list[str]:
    rows = await hub.db.fetchall(
        "SELECT m.body FROM messages m JOIN members x ON x.room_id=m.room_id AND x.agent_id=? JOIN rooms r ON r.id=m.room_id AND r.kind='dm'"
        " WHERE json_extract(m.data,'$.kind')=? ORDER BY m.seq",
        (to, kind),
    )
    return [r["body"] for r in rows]


@pytest.fixture
def asks(monkeypatch):
    monkeypatch.setattr(ask_owner, "ON", True)


async def ask(hub, k: str, ctx=ME) -> str:
    q = await ask_owner.create(hub.db, hub.app.state, ctx, "Deploy tonight?", ["yes", "no"], "no", 60, card=k)  # fmt: skip
    return q["ask_id"]


# ------------------------------------------------------------------------------------------------ waits that end by themselves
@pytest.mark.parametrize("form", ["on card", "agent, until card", "team, until card"])
async def test_a_wait_for_a_card_ends_when_that_card_is_complete(hub, repo, form):
    t = await setup(hub, repo)
    a, b = await card(hub, t, "First", "in_progress"), await card(hub, t, "Second", "in_progress")
    await t.call("lead", "POST", f"/v1/tasks/{a}/reassign", json={"assignee": E2})
    if form == "on card":
        r = await wait(t, b, "card", a)
        assert (
            r.json()["blocker"]["on_id"] == E2
        )  # whose turn it is: that card's holder, who is told
        assert len(await told(hub, E2, "task_blocked")) == 1
    else:
        r = await wait(t, b, *(("agent", E2) if form[0] == "a" else ("team", "kg2")), f"card:{a}")
    assert r.status_code == 200 and r.json()["blocker"]["until"] == f"card:{a}", r.text
    await sweep.sweep_once(hub.app.state)
    assert await stage_of(t, b) == "blocked"
    assert (await move(t, "e2", a, "complete")).status_code == 200
    await sweep.sweep_once(hub.app.state)
    await sweep.sweep_once(hub.app.state)
    assert await stage_of(t, b) == "in_progress"
    said = await told(hub, E1, "task_unblocked")
    assert len(said) == 1 and f"cleared: card {a} is complete" in said[0]


async def test_a_wait_for_a_date_ends_on_it_and_wakes_nobody_before(hub, repo):
    t = await setup(hub, repo)
    k = await card(hub, t, "After the holidays", "in_progress")
    soon = (datetime.now(UTC) + timedelta(days=2)).isoformat()
    r = await wait(t, k, "date", soon)
    assert r.status_code == 200 and r.json()["notified"] == [], r.text
    await sweep.sweep_once(hub.app.state)
    assert await stage_of(t, k) == "blocked"
    await put(hub, "UPDATE task_blockers SET until_id=? WHERE task_id=?", in_seconds(-1), k)
    await sweep.sweep_once(hub.app.state)
    assert await stage_of(t, k) == "in_progress"
    assert "cleared: " in (await told(hub, E1, "task_unblocked"))[0]


@pytest.mark.parametrize(
    "kind,on,until,code",
    [
        ("card", "01NOSUCHCARD", None, 404),
        ("card", "done", None, 409),
        ("card", "canceled", None, 409),
        ("agent", E2, "card:done", 409),
        ("agent", E2, "someday", 422),
        ("agent", E2, 7, 422),
        ("agent", E2, "date:yesterday", 422),
        ("date", "2020-01-01", None, 422),
        ("date", "2030-01-01", "date:2027-02-01", 422),
        ("machine", "mini", None, 422),
    ],
)
async def test_an_end_that_cannot_come_is_refused(hub, repo, kind, on, until, code):
    t = await setup(hub, repo)
    k = await card(hub, t, "Waits", "in_progress")
    if "done" in (on, str(until)[5:]) or on == "canceled":
        other = await at_stage(hub, t, "Other", "complete")
        await put(hub, "UPDATE tasks SET state=? WHERE message_id=?", "canceled" if on == "canceled" else "completed", other)  # fmt: skip
        on, until = (other if kind == "card" else on), (f"card:{other}" if until else None)
    assert (await wait(t, k, kind, on, until)).status_code == code
    assert await stage_of(t, k) == "in_progress"


async def test_a_card_of_a_team_i_am_not_in_is_not_there_for_me(hub, repo):
    from tests.teams.conftest import make_team

    t = await setup(hub, repo)
    other = await make_team(hub, "abc", "Other team")
    r = await other.call("lead", "POST", "/v1/teams/abc/tasks", json={"title": "Theirs"})
    k = await card(hub, t, "Waits", "in_progress")
    assert (await wait(t, k, "card", r.json()["id"])).status_code == 404
    # Ayman sees both, and a card nobody holds yet is its lead's turn
    got = await wait(t, k, "card", r.json()["id"], who="owner")
    assert got.status_code == 200 and got.json()["blocker"]["on_id"] == "abc-lead-1"


async def test_rings_are_refused(hub, repo, monkeypatch):
    monkeypatch.setattr(derive, "ON", True)
    t = await setup(hub, repo)
    a, b, c = [await card(hub, t, x, "in_progress") for x in "ABC"]
    assert (await wait(t, a, "card", a)).status_code == 409
    assert (await wait(t, b, "card", a)).status_code == 200
    assert (await wait(t, c, "card", b)).status_code == 200
    assert (await wait(t, a, "card", c)).status_code == 409
    assert await stage_of(t, a) == "in_progress"
    # a parent waits for its children: a child cannot wait for it, nor can what waits for it become its child
    parent, (one, two) = await family(hub, t)
    assert (await move(t, "e1", one, "in_progress")).status_code == 200
    assert (await wait(t, one, "card", parent)).status_code == 409
    d = await card(hub, t, "D", "in_progress")
    assert (await wait(t, d, "card", parent)).status_code == 200
    r = await t.call("lead", "PUT", f"/v1/tasks/{d}/parent", json={"parent_id": parent})
    assert r.status_code == 409
    assert (await wait(t, one, "card", two)).status_code == 200  # one child for another is fine
    # and a wait that is over is no ring
    assert (await t.call("e1", "POST", f"/v1/tasks/{b}/unblock", json={})).status_code == 200
    assert (await wait(t, a, "card", c)).status_code == 200  # c still waits for b, b for nothing
    assert (await wait(t, b, "card", a)).status_code == 409


async def test_nothing_is_cleared_while_the_hub_is_paused_and_it_is_when_it_resumes(hub, repo):
    t = await setup(hub, repo)
    a, b = await card(hub, t, "First", "in_progress"), await card(hub, t, "Second", "in_progress")
    await wait(t, b, "card", a)
    assert (await move(t, "e1", a, "complete")).status_code == 200
    await Limits.set_paused(hub.db, "ayman", True)
    await sweep.sweep_once(hub.app.state)
    assert await state_of(hub, b) == "input_required"
    await Limits.set_paused(hub.db, "ayman", False)
    await sweep.sweep_once(hub.app.state)
    assert await state_of(hub, b) == "working"


async def test_one_card_that_fails_does_not_hold_up_the_others(hub, repo, monkeypatch):
    t = await setup(hub, repo)
    ks = [await card(hub, t, x, "in_progress") for x in "ABC"]
    for k in ks[1:]:
        await wait(t, k, "card", ks[0])
    await move(t, "e1", ks[0], "complete")
    real = pipeline.unblock_task

    async def broken(db, state, ctx, task_id, *a, **kw):
        if task_id == ks[1]:
            raise RuntimeError("boom")
        return await real(db, state, ctx, task_id, *a, **kw)

    monkeypatch.setattr(pipeline, "unblock_task", broken)
    assert await blockers.clear(hub.db, hub.app.state) == [ks[2]]


# ------------------------------------------------------------------------------------------------ a wait on Ayman
@pytest.mark.parametrize("until", ["card", "date"])
async def test_a_card_or_a_date_is_refused_as_the_end_of_a_wait_on_him(hub, repo, until):
    t = await setup(hub, repo)
    mine, k = await card(hub, t, "Trivial", "in_progress"), await card(hub, t, "His", "in_progress")
    end = f"card:{mine}" if until == "card" else "date:2027-06-01"
    r = await wait(t, k, "owner", "ayman", end)
    assert r.status_code == 422 and "ask_owner" in r.text
    # also if such a row were there, by whatever way: nothing ends it
    await wait(t, k, "owner", "ayman")
    past = in_seconds(-60)
    await put(hub, "UPDATE task_blockers SET until_kind=?, until_id=? WHERE task_id=?", until, mine if until == "card" else past, k)  # fmt: skip
    await move(t, "e1", mine, "complete")
    await sweep.sweep_once(hub.app.state)
    assert await stage_of(t, k) == "blocked"


@pytest.mark.parametrize("form", [("ask", "Q", None), ("owner", "ayman", "ask:Q"), ("agent", E2, "ask:Q")])  # fmt: skip
async def test_an_old_question_cannot_be_tied_to_a_card(hub, repo, asks, form):
    """Else a yes to anything would read as his yes to this card."""
    t = await setup(hub, repo)
    a, k = await card(hub, t, "Asked about", "in_progress"), await card(hub, t, "Not", "in_progress")  # fmt: skip
    q = await ask(hub, a)
    kind, on, until = (x.replace("Q", q) if x else x for x in form)
    assert (await wait(t, k, kind, on, until)).status_code == 422


@pytest.mark.parametrize(
    "by,left", [("ayman", "in_progress"), ("default", "blocked"), ("late", "blocked")]
)
async def test_only_his_own_answer_ends_a_wait_on_him(hub, repo, asks, by, left):
    t = await setup(hub, repo)
    k = await card(hub, t, "Deploy", "in_progress")
    q = await ask(hub, k)
    assert await stage_of(t, k) == "blocked"
    if by == "ayman":
        con = await login(hub)
        r = await con.post("/dashboard/home/answer", data={"ask_id": q, "choice": 0}, headers=HX)
        assert r.status_code == 200
        assert await stage_of(t, k) == "in_progress"  # at once, so that the asker finds it open
        assert await told(hub, E1, "task_unblocked") == []  # his answer itself told it
    else:
        await put(hub, "UPDATE owner_asks SET deadline=? WHERE id=?", in_seconds(-5), q)
        if by == "late":
            with pytest.raises(HubError):
                await ask_owner.answer(hub.db, hub.app.state, AYMAN, q, 0)
        else:
            await ask_owner.sweep(hub.db, hub.app.state)
        said = await told(hub, E1, "answer")
        assert len(said) == 1 and k in said[0] and "still waits on him" in said[0]
    await sweep.sweep_once(hub.app.state)
    assert await stage_of(t, k) == left
    closed = await hub.db.fetchone("SELECT detail FROM audit_log WHERE action='task.unblock' AND target=?", (k,))  # fmt: skip
    assert (closed is not None and f"cleared: Ayman answered ask {q}" in closed["detail"]) == (
        by == "ayman"
    )


async def test_he_sees_one_row_that_names_the_card_and_after_the_default_the_card(hub, repo, asks):
    t = await setup(hub, repo)
    k = await card(hub, t, "Ship the reader", "in_progress")
    at = await hub.db.fetchone("SELECT MAX(seq) s FROM messages")
    q = await ask(hub, k)

    async def rows():
        got = await needs_card.build(hub.db, hub.app.state, "ayman", datetime.now(UTC))
        return [(r["type"], r["title"], "Ship the reader" in r["title"] + r["why"]) for r in got["rows"] if r["type"] in ("ask", "task")]  # fmt: skip

    assert await rows() == [("ask", "Deploy tonight?", True)]
    parts = [p for c in (await home._gather(hub.db, "ayman", datetime.now(UTC)))["agents"] for p in c["parts"]]  # fmt: skip
    assert not [p for p in parts if p["type"] in ("task", "blocker")]
    to_him = await hub.db.fetchall(
        "SELECT json_extract(data,'$.alert') a FROM messages WHERE seq > ? AND room_id LIKE '%ayman%'", (at["s"],)
    )  # fmt: skip
    assert [r["a"] for r in to_him] == ["owner_ask"]  # one push, not a second one for the card
    await put(hub, "UPDATE owner_asks SET deadline=? WHERE id=?", in_seconds(-5), q)
    await ask_owner.sweep(hub.db, hub.app.state)
    assert await rows() == [("task", "Ship the reader", True)]


@pytest.mark.parametrize("why", ["not mine", "backlog", "already blocked", "no such", "permission"])
async def test_a_question_makes_only_ones_own_running_card_wait(hub, repo, asks, why):
    t = await setup(hub, repo)
    k = await card(hub, t, "Card", "backlog" if why == "backlog" else "in_progress")
    if why == "not mine":
        await t.call("lead", "POST", f"/v1/tasks/{k}/reassign", json={"assignee": E2})
    if why == "already blocked":
        await block(t, k, "agent", E2)
    kw: dict[str, Any] = {"reply": "hook"} if why == "permission" else {}
    before = await state_of(hub, k)
    with pytest.raises(HubError):
        await ask_owner.create(hub.db, hub.app.state, ME, "Q?", ["a", "b"], "a", 60, card="01NONE" if why == "no such" else k, **kw)  # fmt: skip
    assert (
        await hub.db.fetchone("SELECT 1 FROM owner_asks") is None
    )  # the question and the wait, or neither
    assert await state_of(hub, k) == before


@pytest.mark.parametrize("door", ["unblock_task", "update_task"])
async def test_the_holder_may_still_go_on_alone_and_he_hears_of_it(hub, repo, door):
    t = await setup(hub, repo)
    k, other = await at_stage(hub, t, "His yes", "blocked"), await card(hub, t, "x", "in_progress")
    await block(t, other, "agent", E2)
    await t.call("e1", "POST", f"/v1/tasks/{other}/unblock", json={})
    assert "went on without you" not in (await digest.build(hub.db))["text"]
    if door == "unblock_task":
        r = await t.call("e1", "POST", f"/v1/tasks/{k}/unblock", json={"note": "going ahead"})
    else:
        r = await t.call("e1", "PUT", f"/v1/tasks/{k}", json={"state": "working"})
    assert r.status_code == 200
    who = await hub.db.fetchone("SELECT resolved_by FROM task_blockers WHERE task_id=?", (k,))
    assert who["resolved_by"] == E1  # under its own name
    text = (await digest.build(hub.db))["text"]
    assert f"went on without you: 1 cards that waited on you ({k})" in text


async def test_his_own_unblock_is_not_told_to_him(hub, repo):
    t = await setup(hub, repo)
    k = await at_stage(hub, t, "His yes", "blocked")
    await t.call("owner", "POST", f"/v1/tasks/{k}/unblock", json={})
    assert "went on without you" not in (await digest.build(hub.db))["text"]


async def test_he_named_as_an_agent_is_still_him(hub, repo):
    """`agent` + `ayman` was taken as a wait on some agent: a date could end it, and he was not told."""
    t = await setup(hub, repo)
    k = await card(hub, t, "His yes", "in_progress")
    r = await wait(t, k, "agent", "ayman", "date:2027-06-01")
    assert r.status_code == 422 and "ask_owner" in r.text
    r = await wait(t, k, "agent", "ayman")
    assert r.status_code == 200 and r.json()["blocker"]["on_kind"] == "owner"
    assert "owner" in r.json()["notified"]


async def test_the_minute_that_ends_one_wait_never_ends_the_next_one(hub, repo, monkeypatch):
    """Between the hub's look and its write the holder may have gone on and asked Ayman: that is another wait."""
    t = await setup(hub, repo)
    a, k = await card(hub, t, "First", "in_progress"), await card(hub, t, "Second", "in_progress")
    await wait(t, k, "card", a)
    await move(t, "e1", a, "complete")
    real = blockers._look

    async def slow(db, b):
        said = await real(db, b)
        assert (await t.call("e1", "POST", f"/v1/tasks/{k}/unblock", json={})).status_code == 200
        await block(t, k)
        return said

    with monkeypatch.context() as m:
        m.setattr(blockers, "_look", slow)
        assert await blockers.clear(hub.db, hub.app.state) == []
    b = await row(hub, k)
    assert b is not None and b["on_kind"] == "owner" and await stage_of(t, k) == "blocked"


@pytest.mark.parametrize("way,word", [("backlog", " parked"), ("canceled", " canceled")])
async def test_he_hears_of_a_card_put_aside_or_canceled_while_it_waited_on_him(hub, repo, way, word):  # fmt: skip
    t = await setup(hub, repo)
    k = await at_stage(hub, t, "His yes", "blocked")
    assert (await move(t, "e1", k, way, note="not now")).status_code == 200
    b = await hub.db.fetchone("SELECT resolved_by FROM task_blockers WHERE task_id=? AND on_kind='owner'", (k,))  # fmt: skip
    assert b["resolved_by"] == E1  # under its own name, not the hub's
    assert f"went on without you: 1 cards that waited on you ({k}{word})" in (await digest.build(hub.db))["text"]  # fmt: skip


@pytest.mark.parametrize("ends", ["unblock_task", "card", "date", "ask", "his button"])
async def test_however_a_wait_ends_the_card_says_working_so_that_the_next_need_is_a_new_one(
    hub, repo, asks, ends
):
    """Who reads the card's updates (his phone's "is this the same need?") sees every end of a wait, also the ones the hub finds itself."""
    t = await setup(hub, repo)
    a, k = await card(hub, t, "First", "in_progress"), await card(hub, t, "Second", "in_progress")
    if ends == "ask":
        await ask_owner.answer(hub.db, hub.app.state, AYMAN, await ask(hub, k), 0)
    elif ends == "card":
        await wait(t, k, "card", a)
        await move(t, "e1", a, "complete")
    elif ends == "date":
        await wait(t, k, "date", "2027-06-01")
        await put(hub, "UPDATE task_blockers SET until_id=? WHERE task_id=?", in_seconds(-1), k)
    else:
        await block(t, k)
        await t.call("e1" if ends == "unblock_task" else "owner", "POST", f"/v1/tasks/{k}/unblock", json={})  # fmt: skip
    await sweep.sweep_once(hub.app.state)
    await block(t, k, reason="and now this")
    said = await hub.db.fetchall(
        "SELECT json_extract(data,'$.state') AS s, json_extract(data,'$.resumed') AS r FROM messages WHERE kind='task_update'"
        " AND json_extract(data,'$.task')=? ORDER BY seq",
        (k,),
    )
    assert [(x["s"], x["r"]) for x in said] == [("working", None), ("input_required", None)] * 2


# ------------------------------------------------------------------------------------------------ blocked while in review
@pytest.mark.parametrize("ends", ["unblock", "ask", "card", "move back to review"])
async def test_a_card_blocked_in_review_comes_back_to_review_with_the_reruns_kept(
    hub, repo, asks, ends
):
    t = await setup(hub, repo)
    first = await card(hub, t, "First", "in_progress")
    k = await card(hub, t, "Needs a sign-in to be checked", "in_progress")
    assert (await move(t, "e1", k, "review", reviewer=E2)).status_code == 200
    await put(hub, "INSERT INTO evidence(id, agent_id, session, kind, cmd, exit_code, repo, head, dirty, at) VALUES ('e',?,'s','cmd','make check',0,'r','h',0,?)", E2, now())  # fmt: skip
    await asyncio.sleep(0.01)
    if ends == "ask":
        q = await ask(hub, k)
    elif ends == "card":
        assert (await wait(t, k, "card", first, who="lead")).status_code == 200
    else:  # its reviewer may say so too: it is the one that is stuck
        assert (await wait(t, k, "owner", "ayman", who="e2")).status_code == 200
    assert (await stage_of(t, k), await state_of(hub, k)) == ("blocked", "review")
    assert (await move(t, "e1", k, "complete")).status_code == 409
    if ends == "ask":
        await ask_owner.answer(hub.db, hub.app.state, AYMAN, q, 0)
    elif ends == "card":
        await move(t, "e1", first, "complete")
        await sweep.sweep_once(hub.app.state)
    elif ends == "unblock":
        r = await t.call("e2", "POST", f"/v1/tasks/{k}/unblock", json={"note": "signed in"})
        assert r.status_code == 200, r.text
    else:
        assert (await move(t, "lead", k, "review")).status_code == 200
    assert (await stage_of(t, k), await state_of(hub, k)) == ("review", "review")
    assert await evidence.rerun(hub.db, E2, k, "ran: make check => 0") == ""


async def test_a_card_blocked_in_review_can_be_sent_back_and_is_offered_that(hub, repo):
    t = await setup(hub, repo)
    k = await card(hub, t, "In review", "review", "x")
    await block(t, k, who="lead")
    con = await login(hub)
    page = (await con.get("/dashboard/fragments/work/teams/kg2/pipeline")).text
    assert 'data-moves="backlog,in_progress,review"' in page
    assert (await move(t, "lead", k, "in_progress", note="redo")).status_code == 200
    assert await state_of(hub, k) == "working" and await row(hub, k) is None
    assert (await told(hub, E1, "task_sent_back"))[0].startswith("Sent back from review")


async def test_home_shows_a_review_that_is_blocked_on_him_as_a_question_not_as_a_review(hub, repo):
    t = await setup(hub, repo)
    r = await t.call("owner", "POST", "/v1/teams/kg2/tasks", json={"title": "His card", "assignee": E1})  # fmt: skip
    k = r.json()["id"]
    for to in ("in_progress", "review"):
        await move(t, "e1", k, to)
    kind = lambda: needs_card.task_rows(hub.db, "ayman", datetime.now(UTC))  # noqa: E731
    assert [x["kind"] for x in await kind()] == ["review"]
    await block(t, k, reason="which plan?")
    got = await kind()
    assert [(x["kind"], x["why"]) for x in got] == [("answer", "which plan?")]
    seen = needs_card.stamp("s", got[0]["seen"])
    await needs_card.act(hub.db, hub.app.state, AYMAN, k, "answer", {"note": "B", "seen": seen}, datetime.now(UTC), "s")  # fmt: skip
    assert await stage_of(t, k) == "review" and [x["kind"] for x in await kind()] == ["review"]
    await block(t, k, "agent", E2)  # it waits for somebody else now: not for him
    assert await kind() == []


async def test_a_block_during_review_is_no_new_hand_in(hub, repo):
    """The commits a card was handed in with are read from its assignee's newest move to review."""
    from hub.rules import hygiene

    t = await setup(hub, repo)
    k = await card(hub, t, "Handed in", "review", "engineer-1-x @abc1234")
    await wait(t, k, "agent", E2)
    await t.call("e1", "POST", f"/v1/tasks/{k}/unblock", json={"note": "go on"})
    cards = await hub.db.fetchall("SELECT message_id AS id, assignee_id FROM tasks")
    assert await hygiene._handed_in(hub.db, cards) == {k: ["abc1234"]}


async def test_the_reviewer_hears_that_the_card_is_back_and_is_not_asked_meanwhile(hub, repo):
    from hub.teams import reviews

    t = await setup(hub, repo)
    k = await card(hub, t, "In review", "in_progress")
    await move(t, "e1", k, "review", reviewer=E2)
    assert [r["id"] for r in await reviews.waiting(hub.db, E2)] == [k]
    await wait(t, k, "owner", "ayman", who="lead")
    assert await reviews.waiting(hub.db, E2) == []
    await t.call("owner", "POST", f"/v1/tasks/{k}/unblock", json={"note": "signed in"})
    assert [r["id"] for r in await reviews.waiting(hub.db, E2)] == [k]
    assert len(await told(hub, E2, "task_unblocked")) == 1


@pytest.mark.parametrize(
    "what,rings", [("owner", True), ("card", False), ("date", False), ("ask", False)]
)
async def test_his_phone_rings_for_what_waits_on_him_and_once(hub, repo, asks, what, rings):
    from hub.delivery.wake import WakeDispatcher

    t = await setup(hub, repo)
    a, k = await card(hub, t, "First", "in_progress"), await card(hub, t, "Second", "in_progress")
    await put(hub, 'UPDATE agents SET wake=\'{"type": "ntfy", "topic": "x"}\' WHERE id=\'ayman\'')
    if what == "ask":
        await ask(hub, k)
    else:
        on = {"owner": "ayman", "card": a, "date": "2027-06-01"}[what]
        assert (await wait(t, k, what, on)).status_code == 200
    got = []

    class Watch(WakeDispatcher):
        def __init__(self, db):
            self.db = db

        async def _note(self, *x):
            got.append(x)

        async def _owner_may(self, *x):
            return True

    row = await hub.db.fetchone(
        "SELECT m.*, r.id AS rid, r.kind AS rkind FROM messages m JOIN rooms r ON r.id=m.room_id WHERE m.kind='task_update' ORDER BY m.seq DESC"
    )
    await Watch(hub.db)._owner_watch(row["seq"], row, "x")
    assert bool(got) is rings


# ------------------------------------------------------------------------------------------------ what it waits for is gone
@pytest.mark.parametrize("gone", ["canceled", "failed", "revoked", "expired", "archived"])
async def test_when_what_it_waits_for_is_gone_the_turn_passes_to_the_lead_once(hub, repo, gone):
    t = await setup(hub, repo)
    k = await card(hub, t, "Waits for something gone", "in_progress")
    if gone in ("canceled", "failed"):
        a = await card(hub, t, "First", "in_progress")
        assert (await wait(t, k, "card", a)).status_code == 200
        assert (await t.call("e1", "PUT", f"/v1/tasks/{a}", json={"state": gone})).status_code == 200  # fmt: skip
    elif gone == "archived":
        await put(hub, "INSERT INTO teams(id,name,host,status,created_at,updated_at) VALUES ('gone','Gone','mini','running','x','x')")  # fmt: skip
        assert (await wait(t, k, "team", "gone")).status_code == 200
        await put(hub, "UPDATE teams SET status='archived' WHERE id='gone'")
    else:
        await hub.make("other-1", scopes=["hub:read", "hub:send", "hub:tasks"])
        assert (await wait(t, k, "agent", "other-1")).status_code == 200
        if gone == "revoked":
            await agents.revoke(hub.db, "ayman", "other-1")
        else:
            await put(hub, "UPDATE agents SET expires_at=? WHERE id='other-1'", in_seconds(-5))
            await reaper.reap_once(hub.db, hub.app.state.notifier)
    for _ in range(3):
        await sweep.sweep_once(hub.app.state)
    said = await told(hub, LEAD, "blocker_passed")
    assert len(said) == 1 and said[0].startswith(f"Your turn: card {k} is blocked, and ")
    b = await row(hub, k)
    assert await stage_of(t, k) == "blocked"  # canceled is not done: nobody is told to go on
    assert (b["on_kind"], b["on_id"], b["until_kind"]) == ("agent", LEAD, None)


async def test_an_agent_that_leaves_many_waiting_is_one_message_to_the_lead(hub, repo):
    t = await setup(hub, repo)
    await hub.make("other-1", scopes=["hub:read", "hub:send", "hub:tasks"])
    ks = [await card(hub, t, f"Card {i}", "in_progress") for i in range(12)]
    for k in ks:
        assert (await wait(t, k, "agent", "other-1", who="owner")).status_code == 200
    await agents.revoke(hub.db, "ayman", "other-1")
    for _ in range(2):
        await sweep.sweep_once(hub.app.state)
    said = await told(hub, LEAD, "blocker_passed")
    assert len(said) == 1 and said[0].startswith("Your turn, 12 cards:") and "and 2 more" in said[0]
    now_on = await hub.db.fetchall("SELECT on_id FROM task_blockers WHERE resolved_at IS NULL")
    assert [r["on_id"] for r in now_on] == [LEAD] * 12


@pytest.mark.parametrize("status", ["paused", "stopped"])
async def test_the_lead_of_a_team_that_does_not_run_is_asked_when_it_runs_again(hub, repo, status):
    t = await setup(hub, repo)
    await hub.make("other-1", scopes=["hub:read", "hub:send", "hub:tasks"])
    k = await card(hub, t, "Waits", "in_progress")
    await wait(t, k, "agent", "other-1")
    await put(hub, "UPDATE teams SET status=? WHERE id='kg2'", status)
    await agents.revoke(hub.db, "ayman", "other-1")
    await sweep.sweep_once(hub.app.state)
    assert await told(hub, LEAD, "blocker_passed") == []
    await put(hub, "UPDATE teams SET status='running' WHERE id='kg2'")
    await sweep.sweep_once(hub.app.state)
    assert len(await told(hub, LEAD, "blocker_passed")) == 1


async def test_the_holder_of_the_card_it_waits_for_is_gone_the_card_is_not(hub, repo):
    t = await setup(hub, repo)
    a, k = await card(hub, t, "First", "in_progress"), await card(hub, t, "Second", "in_progress")
    await t.call("lead", "POST", f"/v1/tasks/{a}/reassign", json={"assignee": E2})
    await wait(t, k, "card", a)
    await agents.revoke(hub.db, "ayman", E2)
    await sweep.sweep_once(hub.app.state)
    b = await row(hub, k)
    assert (b["on_id"], b["until_kind"], b["until_id"]) == (LEAD, "card", a)
    assert (await move(t, "lead", a, "in_progress")).status_code == 200
    assert (await move(t, "lead", a, "complete")).status_code == 200
    await sweep.sweep_once(hub.app.state)
    assert await stage_of(t, k) == "in_progress"


# ------------------------------------------------------------------------------------------------ its own holder is gone
@pytest.mark.parametrize("how", ["revoked", "expired", "removed", "revoked before"])
@pytest.mark.parametrize("frm", ["backlog", "in_progress", "blocked", "review", "parked"])
async def test_the_cards_of_a_holder_that_is_gone_are_nobodys_and_keep_what_they_wait_for(
    hub, repo, frm, how
):
    t = await setup(hub, repo)
    k = await at_stage(hub, t, "Held", "in_progress" if frm == "parked" else frm)
    if frm == "parked":
        await move(t, "e1", k, "backlog", note="later")
    if how == "revoked":
        await agents.revoke(hub.db, "ayman", E1)
    elif how == "revoked before":  # by the code that did not release them
        await put(hub, "UPDATE agents SET revoked_at=? WHERE id=?", now(), E1)
        await reaper.reap_once(hub.db, hub.app.state.notifier)
    elif how == "expired":
        await put(hub, "UPDATE agents SET expires_at=? WHERE id=?", in_seconds(-5), E1)
        await reaper.reap_once(hub.db, hub.app.state.notifier)
    else:
        assert (await t.call("owner", "DELETE", f"/v1/teams/kg2/members/{E1}")).status_code < 300
    r = await hub.db.fetchone("SELECT state, assignee_id FROM tasks WHERE message_id=?", (k,))
    kept = {"blocked": "input_required", "review": "review"}
    assert (r["state"], r["assignee_id"]) == (kept.get(frm, "submitted"), None)
    assert (await row(hub, k) is not None) == (frm in ("blocked", "parked"))
    # the lead hears of those that sit where nobody looks, once a day; the rest are in the backlog
    for hours in (0, 1):
        await forgotten.sweep(hub.db, None, datetime.now(UTC) + timedelta(hours=hours))
    said = [d for d in await dms(hub, "unheld_cards") if k in d["body"]]
    assert len(said) == (1 if frm in ("blocked", "review") else 0)
    # and another member can take it on and finish it
    assert (await t.call("lead", "POST", f"/v1/tasks/{k}/reassign", json={"assignee": E2})).status_code == 200  # fmt: skip
    if frm == "blocked":
        assert (await t.call("e2", "POST", f"/v1/tasks/{k}/unblock", json={})).status_code == 200
    if frm in ("backlog", "in_progress", "parked"):
        assert (await move(t, "e2", k, "in_progress")).status_code == 200
    assert (await move(t, "e2", k, "complete")).status_code == 200


async def test_a_card_that_nobody_holds_goes_to_the_backlog_when_its_wait_ends(hub, repo):
    t = await setup(hub, repo)
    k = await at_stage(hub, t, "Held", "blocked")
    await agents.revoke(hub.db, "ayman", E1)
    assert (await t.call("lead", "POST", f"/v1/tasks/{k}/unblock", json={})).status_code == 200
    assert await stage_of(t, k) == "backlog"  # in progress with nobody would be looked at by nobody


async def test_a_reviewer_that_is_gone_is_said_to_be_gone(hub, repo):
    t = await setup(hub, repo)
    k = await card(hub, t, "To review", "in_progress")
    await move(t, "e1", k, "review", reviewer=E2)
    await agents.revoke(hub.db, "ayman", E2)
    await forgotten.sweep(hub.db, None, datetime.now(UTC) + timedelta(hours=25))
    said = [d["body"] for d in await dms(hub, "review_waiting")]
    assert len(said) == 1 and f"{E2} was asked and is gone" in said[0]


# ------------------------------------------------------------------------------------------------ no path leaves a row behind
@pytest.mark.parametrize(
    "to", ["submitted", "working", "review", "completed", "failed", "canceled"]
)
async def test_any_change_of_state_ends_the_wait_whoever_writes_it(hub, repo, to):
    t = await setup(hub, repo)
    k = await at_stage(hub, t, to, "blocked")
    await put(hub, "UPDATE tasks SET updated_at='x', state='input_required' WHERE message_id=?", k)
    assert await row(hub, k) is not None  # nothing changed
    await put(hub, "UPDATE tasks SET state=? WHERE message_id=?", to, k)
    assert await row(hub, k) is None


async def test_the_migration_closes_rows_left_open_and_keeps_the_real_ones(tmp_path, monkeypatch):
    old = tmp_path / "old"
    old.mkdir()
    for version, path in migrations._migration_files():
        if version < 75:
            shutil.copy(path, old)
    real = migrations.MIGRATIONS_DIR
    db = await Database.open(str(tmp_path / "hub.db"))
    try:
        monkeypatch.setattr(migrations, "MIGRATIONS_DIR", old)
        await migrations.migrate(db)
        async with db.write() as c:
            await c.execute("INSERT INTO agents(id, kind, trust_tier, lifecycle, scopes, created_at) VALUES ('a','human','local','permanent','[]','x')")  # fmt: skip
            await c.execute("INSERT INTO rooms(id, kind, created_by, created_at) VALUES ('r','group','a','x')")  # fmt: skip
            for s in ("submitted", "working", "input_required", "review", "completed", "canceled"):
                await c.execute("INSERT INTO messages(id, room_id, sender_id, kind, body, created_at) VALUES (?,'r','a','task','b','x')", (s,))  # fmt: skip
                await c.execute("INSERT INTO tasks(message_id, state, updated_at) VALUES (?,?,'x')", (s, s))  # fmt: skip
                await c.execute("INSERT INTO task_blockers(id, task_id, on_kind, on_id, reason, created_at) VALUES (?,?,'owner','ayman','r','x')", (s, s))  # fmt: skip
        monkeypatch.setattr(migrations, "MIGRATIONS_DIR", real)
        assert 75 in await migrations.migrate(db)
        left = await db.fetchall("SELECT id FROM task_blockers WHERE resolved_at IS NULL")
        assert [r["id"] for r in left] == ["input_required"]
        assert len(await db.fetchall("SELECT id FROM task_blockers")) == 6
        with pytest.raises(Exception, match="constraint"):
            async with db.write() as c:
                await c.execute("UPDATE task_blockers SET until_kind='someday'")
        assert not await db.fetchall("PRAGMA foreign_key_check")
    finally:
        await db.close()


# every place that writes a card's state. One more is one more place to know the rules of docs/80 §4 (who may, what it needs, the audit row,
# the task_update message, the parent): prefer pipeline.move_task, dtasks.update_task or blockers.park. If it must be, add it here
WRITERS = {
    "hub/delivery/tasks.py": 3,  # claim, update, release (holder gone)
    "hub/rules/hygiene.py": 1,  # a commit that names the card
    "hub/teams/blockers.py": 3,  # park, block, a new card that starts after another (block_task would post and ring; there is nobody to tell yet)
    "hub/teams/cardtruth.py": 1,  # nobody's card, a week untouched
    "hub/teams/cloud.py": 1,  # a cloud session that fell silent: its card goes back to waiting
    "hub/teams/coverage.py": 1,  # the hub's own dead cards
    "hub/teams/derive.py": 1,  # git
    "hub/teams/pipeline.py": 3,  # take, move, unblock
    "hub/teams/project_tasks.py": 1,  # undo or hand-over of an unstarted task: one place for both
    "hub/teams/reviews.py": 1,  # a verdict
    "hub/teams/truth.py": 1,  # his Close or Accept
}


@pytest.mark.guard
def test_the_writers_of_a_cards_state_are_known():
    root = Path(__file__).resolve().parents[2]
    found: dict[str, int] = {}
    for p in sorted((root / "hub").rglob("*.py")):
        flat = re.sub(r'"\s*(?:#[^\n]*)?\n\s*f?"', "", p.read_text())
        n = len(re.findall(r"UPDATE tasks SET (?:\w+=(?:\?|NULL|'[^']*'),\s*)*state=", flat))
        if n:
            found[str(p.relative_to(root))] = n
    assert found == WRITERS


async def test_the_real_clear_runs_with_the_minute_sweep(hub, repo, monkeypatch):
    calls = []

    async def seen(db, state, ask_id=None):
        calls.append(ask_id)
        return []

    monkeypatch.setattr(blockers, "clear", seen)
    await setup(hub, repo)
    await sweep.sweep_once(hub.app.state)
    assert calls == [None] and truth.ON


@pytest.mark.parametrize("how", ["revoked", "expired", "removed"])
@pytest.mark.parametrize("who", ["e2", "lead"])
async def test_changes_asked_on_a_card_that_nobody_holds_any_more_reach_somebody(
    hub, repo, how, who
):
    """Handed in, then its holder is gone, then the verdict: it stood in progress with nobody, where no check looks."""
    t = await setup(hub, repo)
    k = await card(hub, t, "Handed in", "in_progress")
    assert (
        await move(t, "e1", k, "review", reviewer=E2 if who == "e2" else LEAD)
    ).status_code == 200
    if how == "revoked":
        await agents.revoke(hub.db, "ayman", E1)
    elif how == "expired":
        await put(hub, "UPDATE agents SET expires_at=? WHERE id=?", in_seconds(-5), E1)
        await reaper.reap_once(hub.db, hub.app.state.notifier)
    else:
        assert (await t.call("owner", "DELETE", f"/v1/teams/kg2/members/{E1}")).status_code < 300
    r = await t.call(who, "POST", f"/v1/tasks/{k}/verdict", json={"verdict": "CHANGES", "note": "one case is missing"})  # fmt: skip
    assert r.status_code == 200 and "Nobody holds this card" in r.json()["warning"], r.text
    assert await stage_of(t, k) == "backlog"
    said = [d["body"] for d in await dms(hub, "task_verdict") if k in d["body"]]
    assert len(said) == (1 if who == "e2" else 0)  # the lead, unless it gave the verdict itself
    assert all("one case is missing" in x and "nobody holds" in x for x in said)
    assert (await t.call("lead", "POST", f"/v1/tasks/{k}/reassign", json={"assignee": E2})).status_code == 200  # fmt: skip
    assert (await move(t, "e2", k, "in_progress")).status_code == 200


async def test_a_card_in_progress_with_nobody_is_told_of_whatever_brought_it_there(hub, repo):
    t = await setup(hub, repo)
    k = await card(hub, t, "Lost", "in_progress")
    await put(hub, "UPDATE tasks SET assignee_id=NULL WHERE message_id=?", k)
    await forgotten.sweep(hub.db, None, datetime.now(UTC))
    assert len([d for d in await dms(hub, "unheld_cards") if k in d["body"]]) == 1


async def test_a_wait_ends_quietly_only_in_a_team_that_runs(hub, repo):
    t = await setup(hub, repo)
    a, k = await card(hub, t, "First", "in_progress"), await card(hub, t, "Second", "in_progress")
    await wait(t, k, "card", a)
    assert (await move(t, "e1", a, "complete", note="done")).status_code == 200
    await put(hub, "UPDATE teams SET status='stopped' WHERE id='kg2'")
    before = await hub.db.fetchone("SELECT COUNT(*) AS n FROM messages")
    await sweep.sweep_once(hub.app.state)
    assert (await row(hub, k))["resolved_at"] is None
    assert (await hub.db.fetchone("SELECT COUNT(*) AS n FROM messages"))["n"] == before["n"]
    await put(hub, "UPDATE teams SET status='running' WHERE id='kg2'")
    await sweep.sweep_once(hub.app.state)
    assert await stage_of(t, k) == "in_progress"


# ------------------------------------------------------------------------------------------------ IDEA-CHAIN: the one waited for
@pytest.mark.parametrize("on", ["agent", "team"])
async def test_whoever_a_card_waits_for_can_end_the_wait_without_seeing_the_team(hub, repo, on):
    from tests.teams.conftest import make_team

    t = await setup(hub, repo)
    other = await make_team(hub, "abc", "Other team")
    stranger = await make_team(hub, "xyz", "Third team")
    k = await card(hub, t, "Waits", "in_progress")
    lead = (await hub.db.fetchone("SELECT lead_agent_id AS a FROM teams WHERE id='abc'"))["a"]
    assert (await wait(t, k, on, lead if on == "agent" else "abc")).status_code == 200
    assert (
        await stranger.call("lead", "POST", f"/v1/tasks/{k}/unblock", json={})
    ).status_code == 404
    r = await other.call("lead", "POST", f"/v1/tasks/{k}/unblock", json={"note": "here it is"})
    assert r.status_code == 200 and r.json() == {"id": k, "stage": "in_progress"}, r.text
    assert await stage_of(t, k) == "in_progress"
    assert "here it is" in (await told(hub, E1, "task_unblocked"))[0]
    # the wait is over, and with it the right to touch the card
    assert (await other.call("lead", "POST", f"/v1/tasks/{k}/unblock", json={})).status_code == 404
