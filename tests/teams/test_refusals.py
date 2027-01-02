# ruff: noqa: F811
"""Item 41, the hub's side: a refusal is one line and one wait on the lead; another model gets the card only by a press of Ayman,
gets its title and details only, and nothing leaves the machine. All refusals here are made up."""

from __future__ import annotations

import ast
import asyncio
import json
import socket
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from hub.auth import scopes as sc
from hub.auth.deps import AuthContext
from hub.messages import attachments as atts
from hub.rooms.errors import HubError
from hub.teams import blockers, other_model, refusals
from hub_teams.refusals import KINDS
from tests.teams.conftest import hub, make_team  # noqa: F401

LEAD, E1, E2 = "kg2-lead-1", "kg2-engineer-1", "kg2-engineer-2"
AYMAN = AuthContext("ayman", "human", "owner", "permanent", None, frozenset(sc.ALL_SCOPES), "t")
SECRET = "the secret words of this conversation"


def at(ago_s: float = 0) -> str:
    when = datetime.now(UTC) - timedelta(seconds=ago_s)
    return when.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def fact(ago_s: float = 0, kind: Any = "cyber", model: Any = "claude-opus-5-6", **more: Any):
    return {"at": at(ago_s), "model": model, "kind": kind, **more}


async def report(t, *facts: dict[str, Any], who: str = E1, by: str = "owner") -> dict[str, Any]:
    body = {
        "host": "mini",
        "members": [{"agent_id": who, "state": "idle", "refusals": list(facts)}],
    }
    r = await t.call(by, "PUT", "/v1/teams/kg2/member-state", json=body)
    assert r.status_code == 200, r.text
    return r.json()


async def card(t, hub, who: str = "e1", title: str = "Paint the shed") -> str:
    r = await t.call("lead", "POST", "/v1/teams/kg2/tasks", json={"title": title, "details": "Two coats, green."})  # fmt: skip
    assert r.status_code == 201, r.text
    k = r.json()["id"]
    r = await t.call(who, "PUT", f"/v1/tasks/{k}/stage", json={"stage": "in_progress"})
    assert r.status_code == 200, r.text
    async with hub.db.write() as c:  # taken up ten minutes ago
        await c.execute("UPDATE tasks SET claimed_at=? WHERE message_id=?", (at(600), k))
    return k


async def one(hub, sql: str, *args: Any) -> Any:
    row = await hub.db.fetchone(sql, args)
    return row[0] if row else None


async def waits(hub, k: str) -> list[Any]:
    return await hub.db.fetchall(
        "SELECT * FROM task_blockers WHERE task_id=? AND resolved_at IS NULL", (k,)
    )


async def to_lead(hub) -> list[str]:
    rows = await hub.db.fetchall(
        "SELECT m.body FROM messages m JOIN members x ON x.room_id=m.room_id AND x.agent_id=? JOIN rooms r ON r.id=m.room_id AND r.kind='dm'"
        " WHERE m.sender_id='system' ORDER BY m.seq",
        (LEAD,),
    )
    return [r["body"] for r in rows]


@pytest.fixture
async def t(hub):
    made = await make_team(hub)
    async with hub.db.write() as c:
        await c.execute("UPDATE teams SET status='running' WHERE id='kg2'")
    hub.app.state.settings.refusal_route = True
    return made


async def press(hub, k: str, ctx: AuthContext = AYMAN) -> Any:
    """The answer, or the status the press was refused with."""
    try:
        return await refusals.give(hub.db, hub.app.state, ctx, k)
    except HubError as e:
        return e.status_code


async def shown(hub, k: str, ctx: AuthContext = AYMAN) -> dict[str, Any]:
    got = await refusals.on_card(hub.db, hub.app.state, ctx, k)
    assert got is not None
    return got


async def answers(hub) -> int:
    return await one(hub, "SELECT COUNT(*) FROM other_model_answers")


async def test_off_nothing_is_kept_asked_for_or_shown(hub, t):
    hub.app.state.settings.refusal_route = False
    k = await card(t, hub)
    got = await report(t, fact())
    assert "refusal_route" not in got
    assert await one(hub, "SELECT COUNT(*) FROM refusals") == 0 and not await waits(hub, k)
    assert await press(hub, k) == 404
    hub.app.state.settings.refusal_route = True
    assert (await report(t))["refusal_route"] is True
    await report(t, fact())
    hub.app.state.settings.refusal_route = False  # switched off while a card waits
    assert await refusals.on_card(hub.db, hub.app.state, AYMAN, k) is None
    assert await press(hub, k) == 404 and await answers(hub) == 0


async def test_a_refusal_waits_for_the_lead_and_a_second_one_sends_nothing(hub, t):
    k = await card(t, hub)
    first = fact(5)
    await report(t, first)
    await report(t, first)  # the host says it again with every report
    (wait,) = await waits(hub, k)
    assert (wait["on_kind"], wait["on_id"], wait["created_by"]) == ("agent", LEAD, "system")
    assert wait["reason"].startswith("the model refused this task (claude-opus-5-6: computer security)")  # fmt: skip
    said = await to_lead(hub)
    assert len(said) == 1 and "Ayman can give it to another model" in said[0]
    n = await one(hub, "SELECT COUNT(*) FROM messages")
    await report(t, first, fact(1, "bio"))
    (again,) = await waits(hub, k)
    assert again["id"] == wait["id"] and ", 2 times now (claude-opus-5-6: biology)" in again["reason"]  # fmt: skip
    assert await one(hub, "SELECT COUNT(*) FROM messages") == n
    rows = await hub.db.fetchall("SELECT * FROM refusals ORDER BY at")
    assert [(r["agent_id"], r["task_id"], r["kind"], r["blocker_id"]) for r in rows] == [(E1, k, "cyber", wait["id"]), (E1, k, "bio", wait["id"])]  # fmt: skip
    assert await one(hub, "SELECT COUNT(*) FROM audit_log WHERE action='task.refused'") == 2
    assert await answers(hub) == 0  # and nobody pressed: nothing was given to anybody


async def test_only_the_five_facts_are_kept_whatever_a_host_sends(hub, t):
    k = await card(t, hub)
    await report(
        t,
        fact(9, SECRET, SECRET, explanation=SECRET, text=SECRET),
        fact(8, {"x": SECRET}, [SECRET]),
        {"at": SECRET, "model": SECRET, "kind": SECRET},
        fact(2 * 86400),  # two days old
        fact(-600),  # from the future
    )
    rows = await hub.db.fetchall("SELECT * FROM refusals")
    assert [(r["model"], r["kind"]) for r in rows] == [("unknown", "other")] * 2
    dump = json.dumps([dict(r) for r in rows] + [dict(w) for w in await waits(hub, k)])
    for table in ("messages", "audit_log", "team_member_state"):
        dump += json.dumps([dict(r) for r in await hub.db.fetchall(f"SELECT * FROM {table}")])
    assert SECRET not in dump


async def test_a_refusal_without_a_card_or_on_a_card_that_waits_already(hub, t):
    told_before = fact(3)
    await report(t, told_before)
    assert await one(hub, "SELECT task_id FROM refusals") is None and await to_lead(hub) == []
    writes: list[int] = []
    plain = hub.db.write
    hub.db.write = lambda *a, **kw: writes.append(1) or plain(*a, **kw)
    await refusals.told(hub.db, hub.app.state, {"id": "kg2"}, E1, [told_before])
    del hub.db.write
    assert writes == []  # known and settled: looked at, not written again
    k = await card(t, hub)
    await report(t, fact(3600 - 60))  # before it took the card up: not about this card
    assert not await waits(hub, k)
    r = await t.call("e1", "POST", f"/v1/tasks/{k}/block", json={"on_kind": "agent", "on_id": E2, "reason": "needs the key"})  # fmt: skip
    assert r.status_code == 200, r.text
    await report(t, fact())
    (wait,) = await waits(hub, k)
    assert wait["on_id"] == E2 and wait["reason"] == "needs the key"
    assert len((await shown(hub, k))["lines"]) == 1 and await press(hub, k) == 409


async def test_nothing_while_the_hub_is_paused_and_afterwards_it_is_caught_up(hub, t, monkeypatch):
    k, said = await card(t, hub), fact()

    async def paused(db) -> bool:
        return True

    with monkeypatch.context() as m:
        m.setattr(refusals.Limits, "is_paused", staticmethod(paused))
        await report(t, said)
        assert not await waits(hub, k)
    await report(t, said)
    assert len(await waits(hub, k)) == 1


async def test_work_that_went_on_or_an_old_refusal_is_a_line_and_stops_no_card(hub, t):
    k = await card(t, hub)
    async with hub.db.write() as c:
        await c.execute("UPDATE tasks SET claimed_at=? WHERE message_id=?", (at(90000), k))
    await report(t, fact(9, over=True), fact(7200, "bio"))
    assert not await waits(hub, k) and await to_lead(hub) == []
    assert len((await shown(hub, k))["lines"]) == 2
    await report(t, fact(1))
    (wait,) = await waits(
        hub, k
    )  # a new one does stop it; and the old line of another kind still counts
    assert "It is not given on" in wait["reason"] and await press(hub, k) == 409


# ---- never without a press of Ayman ------------------------------------------------------------------------------------------------
class Abroad(other_model.StandIn):
    """Made up: a model that leaves the machine. It sends nothing either; it only says so."""

    sends_to = "a provider in another country"


@pytest.mark.parametrize("model", [other_model.StandIn, Abroad])
async def test_only_ayman_presses_whatever_the_model(hub, t, monkeypatch, model):
    monkeypatch.setattr(other_model, "chosen", model)
    k = await card(t, hub)
    await report(t, fact())
    work = frozenset({"hub:read", "hub:send", "hub:tasks", "hub:directives"})
    for who, more, code in ((LEAD, (), 403), (E1, (), 403), (E2, (), 403), ("director", ("hub:teams",), 403), ("outsider", (), 404), ("zz-lead-1", (), 404)):  # fmt: skip
        ctx = AuthContext(who, "claude_code", "local", "permanent", None, work | set(more), "t")
        assert await press(hub, k, ctx) == code, who
    for who, tier in (("system", "owner"), ("adm", "owner"), ("ayman", "local")):
        ctx = AuthContext(who, "system", tier, "permanent", None, frozenset(sc.ALL_SCOPES), "t")
        assert await press(hub, k, ctx) == 403, who
        assert not (await shown(hub, k, ctx))["button"]
    assert await answers(hub) == 0
    seen = await shown(hub, k)
    assert seen["button"] and seen["where"] == (
        "It sends the title and details to a provider in another country."
        if model is Abroad
        else "It stays on this Mac."
    )
    assert (await press(hub, k))["checked"] is False
    assert await one(hub, "SELECT pressed_by FROM other_model_answers") == "ayman"
    assert not (await shown(hub, k))["button"]
    assert await press(hub, k) == 409  # one press, one answer
    assert len(await waits(hub, k)) == 1  # it still waits: the lead checks the answer


async def test_there_is_no_v1_route_to_press(hub, t):
    k = await card(t, hub)
    await report(t, fact())
    for who in ("owner", "lead", "e1"):  # also with the owner's own token
        r = await t.call(who, "POST", f"/v1/tasks/{k}/another-model")
        assert r.status_code == 404 and r.json() == {"detail": "Not Found"}, r.text
    assert await answers(hub) == 0 and (await shown(hub, k))["button"]  # it could be pressed
    paths = set(hub.app.openapi()["paths"])  # every route of every router
    assert "/v1/tasks/{task_id}/block" in paths
    assert not [p for p in paths if "model" in p and p.startswith("/v1/tasks")]


async def test_no_press_once_the_card_waits_for_something_else(hub, t):
    k = await card(t, hub)
    await report(t, fact())
    r = await t.call("lead", "POST", f"/v1/tasks/{k}/unblock", json={"note": "worded anew"})
    assert r.status_code == 200, r.text
    assert await press(hub, k) == 409  # nothing waits
    r = await t.call("e1", "POST", f"/v1/tasks/{k}/block", json={"on_kind": "agent", "on_id": E2, "reason": "needs the key"})  # fmt: skip
    assert r.status_code == 200, r.text
    assert await press(hub, k) == 409 and await answers(hub) == 0
    seen = await shown(hub, k)
    assert len(seen["lines"]) == 1 and not seen["button"]


async def test_the_sweeps_and_reports_never_give_a_card_on(hub, t, monkeypatch):
    k = await card(t, hub)
    given: list[Any] = []
    monkeypatch.setattr(other_model, "chosen", lambda: given.append(1) or other_model.StandIn())
    await report(t, fact(4), fact(3))
    await blockers.clear(hub.db, hub.app.state)
    await report(t, fact(2))
    await asyncio.sleep(0)
    assert given == [] and await answers(hub) == 0 and len(await waits(hub, k)) == 1


# ---- a list of what may be given on: whatever is not on it may not ---------------------------------------------------------------------
@pytest.mark.parametrize(
    "kind", [*sorted(KINDS - {"cyber"}), "other", "not_said", "a_kind_of_tomorrow", None]
)
@pytest.mark.parametrize("first", [True, False])
async def test_only_computer_security_is_given_on(hub, t, kind, first):
    k = await card(t, hub)
    two = (fact(3, kind), fact(1)) if first else (fact(3), fact(1, kind))
    await report(t, *two)
    (wait,) = await waits(hub, k)
    assert wait["reason"].endswith("It is not given on: change the task or drop it")
    seen = await shown(hub, k)
    assert not seen["button"] and seen["not_given"] == (
        "The model refused this. It is not given on: change the task or drop it."
    )
    assert await press(hub, k) == 409 and await answers(hub) == 0


# ---- what another model gets, and that nothing leaves the machine -------------------------------------------------------------------
async def test_it_gets_title_and_details_only_and_the_answer_hangs_on_the_card(hub, t, monkeypatch):
    k = await card(t, hub)
    r = await t.call("e1", "PUT", f"/v1/tasks/{k}/stage", json={"stage": "in_progress", "note": SECRET})  # fmt: skip
    assert r.status_code == 200, r.text
    await report(t, fact())
    seen: list[Any] = []

    class Spy(other_model.StandIn):
        async def answer(self, card):
            seen.append(card)
            return await super().answer(card)

    monkeypatch.setattr(other_model, "chosen", Spy)

    def no_network(*a: Any, **kw: Any) -> None:
        raise AssertionError("something tried to leave the machine")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    got = await refusals.give(hub.db, hub.app.state, AYMAN, k)
    assert seen == [other_model.Card("Paint the shed", "Two coats, green.")]
    (env,) = await atts.attach(hub.db, [{"id": k}])
    assert [f["name"] for f in env["attachments"]] == ["answer by another model, not checked.md"]
    _, path = await atts.open_for(hub.db, hub.app.state.settings, AYMAN, got["file"]["id"])
    text = path.read_text()
    assert text.startswith("> By another model (stand-in on this machine), not checked.")
    assert SECRET not in text
    told = [x for x in await to_lead(hub) if "Another model answered" in x]
    assert len(told) == 1 and got["file"]["id"] in told[0]  # Ayman pressed: the lead hears of it


def test_the_stand_in_cannot_reach_a_network_or_start_a_program():
    tree = ast.parse(Path(other_model.__file__).read_text())
    names = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    names |= {str(n.module) for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert names == {"__future__", "dataclasses", "typing"}
    assert type(other_model.chosen()) is other_model.StandIn


async def test_no_answer_or_none_in_time_can_be_asked_for_again(hub, t, monkeypatch):
    k = await card(t, hub)
    await report(t, fact())

    class Broken(other_model.StandIn):
        async def answer(self, card):
            raise RuntimeError("no")

    class Slow(other_model.StandIn):
        async def answer(self, card):
            await asyncio.sleep(30)
            return await super().answer(card)

    for model in (Broken, Slow):
        with monkeypatch.context() as m:
            m.setattr(other_model, "chosen", model)
            m.setattr(refusals, "ANSWER_S", 0.05)
            assert await asyncio.wait_for(press(hub, k), 10) == 502
        seen = await shown(hub, k)
        assert seen["answers"][0]["state"] == "failed" and seen["button"]
    assert isinstance(await press(hub, k), dict)
    assert await one(hub, "SELECT COUNT(*) FROM attachments WHERE message_id=?", k) == 1


async def test_a_press_the_hub_did_not_live_to_answer_counts_as_failed(hub, t, monkeypatch):
    k = await card(t, hub)
    await report(t, fact())
    asked, go_on = asyncio.Event(), asyncio.Event()

    class Held(other_model.StandIn):
        async def answer(self, card):
            asked.set()
            await go_on.wait()
            return await super().answer(card)

    async def lost() -> None:
        async with hub.db.write() as c:
            await c.execute(
                "UPDATE other_model_answers SET pressed_at=?", (at(refusals.LOST_S + 1),)
            )

    with monkeypatch.context() as m:
        m.setattr(other_model, "chosen", Held)
        cut = asyncio.create_task(press(hub, k))
        await asyncio.wait_for(asked.wait(), 10)
        cut.cancel()  # the hub stops in the middle
        await asyncio.gather(cut, return_exceptions=True)
        assert await one(hub, "SELECT state FROM other_model_answers") == "asked"
        assert not (await shown(hub, k))["button"] and await press(hub, k) == 409  # not yet
        await lost()
        seen = await shown(hub, k)
        assert seen["button"] and seen["answers"][0]["state"] == "failed"
        asked.clear()
        slow = asyncio.create_task(press(hub, k))
        await asyncio.wait_for(asked.wait(), 10)
        await lost()
    assert isinstance(await press(hub, k), dict)  # asked once more, and answered
    go_on.set()
    assert (
        await asyncio.wait_for(slow, 10) == 502
    )  # the earlier answer comes too late: it is not hung on the card
    assert await one(hub, "SELECT state FROM other_model_answers") == "answered"
    assert await one(hub, "SELECT COUNT(*) FROM attachments") == 1
