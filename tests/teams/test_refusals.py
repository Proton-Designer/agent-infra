# ruff: noqa: F811
"""Item 41, the hub's side: a refusal is one line and one wait on the lead; another model gets the card only by a press of Ayman or
the lead, gets its title and details only, and nothing leaves the machine. All refusals here are made up."""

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


async def press(t, k: str, who: str = "lead"):
    return await t.call(who, "POST", f"/v1/tasks/{k}/another-model")


async def answers(hub) -> int:
    return await one(hub, "SELECT COUNT(*) FROM other_model_answers")


async def test_off_nothing_is_kept_asked_for_or_shown(hub, t):
    hub.app.state.settings.refusal_route = False
    k = await card(t, hub)
    got = await report(t, fact())
    assert "refusal_route" not in got
    assert await one(hub, "SELECT COUNT(*) FROM refusals") == 0 and not await waits(hub, k)
    assert (await press(t, k)).status_code == 404
    hub.app.state.settings.refusal_route = True
    assert (await report(t))["refusal_route"] is True
    await report(t, fact())
    hub.app.state.settings.refusal_route = False  # switched off while a card waits
    assert await refusals.on_card(hub.db, hub.app.state, AYMAN, k) is None
    with pytest.raises(HubError):
        await refusals.give(hub.db, hub.app.state, AYMAN, k)
    assert await answers(hub) == 0


async def test_a_refusal_waits_for_the_lead_and_a_second_one_sends_nothing(hub, t):
    k = await card(t, hub)
    first = fact(5)
    await report(t, first)
    await report(t, first)  # the host says it again with every report
    (wait,) = await waits(hub, k)
    assert (wait["on_kind"], wait["on_id"], wait["created_by"]) == ("agent", LEAD, "system")
    assert wait["reason"].startswith("the model refused this task (claude-opus-5-6: computer security)")  # fmt: skip
    said = await to_lead(hub)
    assert len(said) == 1 and f"hub-card another-model {k}" in said[0]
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
        fact(7200),  # two hours old
        fact(-600),  # from the future
    )
    rows = await hub.db.fetchall("SELECT * FROM refusals")
    assert [(r["model"], r["kind"]) for r in rows] == [("unknown", "other")] * 2
    dump = json.dumps([dict(r) for r in rows] + [dict(w) for w in await waits(hub, k)])
    for table in ("messages", "audit_log", "team_member_state"):
        dump += json.dumps([dict(r) for r in await hub.db.fetchall(f"SELECT * FROM {table}")])
    assert SECRET not in dump


async def test_a_refusal_without_a_card_or_on_a_card_that_waits_already(hub, t):
    await report(t, fact(3))
    assert await one(hub, "SELECT task_id FROM refusals") is None and await to_lead(hub) == []
    k = await card(t, hub)
    await report(t, fact(3600 - 60))  # before it took the card up: not about this card
    assert not await waits(hub, k)
    r = await t.call("e1", "POST", f"/v1/tasks/{k}/block", json={"on_kind": "agent", "on_id": E2, "reason": "needs the key"})  # fmt: skip
    assert r.status_code == 200, r.text
    await report(t, fact())
    (wait,) = await waits(hub, k)
    assert wait["on_id"] == E2 and wait["reason"] == "needs the key"
    assert (await press(t, k)).status_code == 409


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


# ---- never without a press of Ayman or the lead -----------------------------------------------------------------------------------
async def test_who_may_press(hub, t):
    k = await card(t, hub)
    await report(t, fact())
    for who, code in (("e1", 403), ("e2", 403), ("director", 403), ("outsider", 404), ("lead_b", 404)):  # fmt: skip
        assert (await press(t, k, who)).status_code == code, who
    for who in ("system", "adm"):  # the hub itself, and an owner-tier identity that is not Ayman
        ctx = AuthContext(who, "system", "owner", "permanent", None, frozenset(sc.ALL_SCOPES), "t")
        with pytest.raises(HubError) as e:
            await refusals.give(hub.db, hub.app.state, ctx, k)
        assert e.value.status_code == 403
    assert await answers(hub) == 0
    r = await press(t, k)
    assert r.status_code == 200 and r.json()["checked"] is False, r.text
    assert await one(hub, "SELECT pressed_by FROM other_model_answers") == LEAD
    assert (await press(t, k)).status_code == 409  # one press, one answer
    assert len(await waits(hub, k)) == 1  # it still waits: the lead checks the answer


async def test_a_lead_never_presses_for_itself(hub, t):
    k = await card(t, hub, "lead")
    await report(t, fact(), who=LEAD)
    (wait,) = await waits(hub, k)
    assert "or Ayman can give it" in wait["reason"] and "hub-card" not in wait["reason"]
    assert (await press(t, k)).status_code == 403
    # its own refusal, on a card that somebody else holds by now
    async with hub.db.write() as c:
        await c.execute("UPDATE tasks SET assignee_id=? WHERE message_id=?", (E2, k))
    assert (await press(t, k)).status_code == 403 and await answers(hub) == 0
    got = await refusals.give(hub.db, hub.app.state, AYMAN, k)
    assert got["file"]["name"] == refusals.FILE


async def test_a_lead_that_took_the_card_over_does_not_press_either(hub, t):
    k = await card(t, hub)
    await report(t, fact())
    async with hub.db.write() as c:  # refused to the engineer, held by the lead by now
        await c.execute("UPDATE tasks SET assignee_id=? WHERE message_id=?", (LEAD, k))
    assert (await press(t, k)).status_code == 403 and await answers(hub) == 0


async def test_no_press_once_the_card_waits_for_something_else(hub, t):
    k = await card(t, hub)
    await report(t, fact())
    r = await t.call("lead", "POST", f"/v1/tasks/{k}/unblock", json={"note": "worded anew"})
    assert r.status_code == 200, r.text
    assert (await press(t, k)).status_code == 409  # nothing waits
    r = await t.call("e1", "POST", f"/v1/tasks/{k}/block", json={"on_kind": "agent", "on_id": E2, "reason": "needs the key"})  # fmt: skip
    assert r.status_code == 200, r.text
    assert (await press(t, k)).status_code == 409 and await answers(hub) == 0
    shown = await refusals.on_card(hub.db, hub.app.state, AYMAN, k)
    assert shown and len(shown["lines"]) == 1 and not shown["button"]


async def test_the_sweeps_and_reports_never_give_a_card_on(hub, t, monkeypatch):
    k = await card(t, hub)
    given: list[Any] = []
    monkeypatch.setattr(other_model, "chosen", lambda: given.append(1) or other_model.StandIn())
    await report(t, fact(4), fact(3))
    await blockers.clear(hub.db, hub.app.state)
    await report(t, fact(2))
    await asyncio.sleep(0)
    assert given == [] and await answers(hub) == 0 and len(await waits(hub, k)) == 1


async def test_harmful_content_is_never_given_on(hub, t):
    k = await card(t, hub)
    await report(t, fact(3, "general_harms"), fact(1))
    (wait,) = await waits(hub, k)
    assert "not given to another model" in wait["reason"] and "hub-card" not in wait["reason"]
    assert (await press(t, k)).status_code == 409
    with pytest.raises(HubError):
        await refusals.give(hub.db, hub.app.state, AYMAN, k)
    shown = await refusals.on_card(hub.db, hub.app.state, AYMAN, k)
    assert shown and shown["never"] and not shown["button"] and await answers(hub) == 0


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


async def test_no_answer_can_be_asked_for_again(hub, t, monkeypatch):
    k = await card(t, hub)
    await report(t, fact())

    class Broken(other_model.StandIn):
        async def answer(self, card):
            raise RuntimeError("no")

    with monkeypatch.context() as m:
        m.setattr(other_model, "chosen", Broken)
        assert (await press(t, k)).status_code == 502
    assert await one(hub, "SELECT state FROM other_model_answers") == "failed"
    assert (await press(t, k)).status_code == 200
    assert await one(hub, "SELECT COUNT(*) FROM attachments WHERE message_id=?", k) == 1
