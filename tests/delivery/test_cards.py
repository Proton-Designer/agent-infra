"""W2-15: case cards come only from completed team tasks that nothing private touches, are short, hold no task body, are seen
by their team alone, and are draft until a second success or Ayman."""

from __future__ import annotations

import json

import pytest

from brain.usage import estimate_tokens
from hub.db.util import new_id, now
from hub.teams import cards
from tests.delivery.conftest import add_message
from tests.delivery.test_ledger import OWNER, ctx, refused

BODY = "Fix the flaky inbox pagination test\nBODYONLYLINE: the long description nobody should copy\nmore of it"


@pytest.fixture(autouse=True)
def on(monkeypatch):
    monkeypatch.setenv("BRAIN_CASE_CARDS", "1")
    cards._last_sync.clear()  # noqa: SLF001
    monkeypatch.setattr(cards, "SYNC_EVERY_S", 0.0)


async def team(hub, name: str, member: str, purpose: str = "build things") -> tuple[str, str]:
    await hub.make(member)
    room = f"room-{name}"
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO rooms(id, name, kind, created_at) VALUES (?,?,'group',?)",
            (room, f"#team-{name}", now()),
        )
        await c.execute(
            "INSERT INTO members(room_id, agent_id, role, joined_at) VALUES (?,?,'member',?)",
            (room, member, now()),
        )
        await c.execute(
            "INSERT INTO teams(id, name, host, room_id, purpose, status, created_at, updated_at)"
            " VALUES (?,?,'mini',?,?,'running',?,?)",
            (name, name, room, purpose, now(), now()),
        )
        await c.execute(
            "INSERT INTO team_members(team_id, agent_id, role_title, model, added_at) VALUES (?,?,'eng','m',?)",
            (name, member, now()),
        )
    return name, room


async def done(
    hub, team_id: str, room: str, who: str, body: str = BODY, state: str = "completed", lines=()
) -> str:
    tid, _ = await add_message(hub, who, room=room, body=body, kind="task", task=True)
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE tasks SET state=?, team_id=?, assignee_id=?, result_ref=?, updated_at=? WHERE message_id=?",
            (state, team_id, who, f"hub:message:{tid}", now(), tid),
        )
        for kind, text in lines:
            await c.execute(
                "INSERT INTO task_ledger(id, task_id, line_type, text, author_id, at) VALUES (?,?,?,?,?,?)",
                (new_id(), tid, kind, text, who, now()),
            )
    return tid


async def test_a_card_is_a_few_lines_and_references_never_the_body(hub):
    alpha, room = await team(hub, "alpha", "w1")
    lines = [("DECISION", f"decision number {i} " + "x" * 180) for i in range(7)] + [
        ("OPEN", "OPENLINE")
    ]
    tid = await done(hub, alpha, room, "w1", lines=lines)
    await done(hub, alpha, room, "w1", body="still going", state="working")
    assert await cards.sync(hub.db) == {"draft": 1, "validated": 0, "rejected": 0}
    got = await cards.get(hub.db, ctx("w1"), tid)
    assert (
        got["title"] == got["problem"] == "Fix the flaky inbox pagination test"
        and got["derived_from"] == tid
    )
    assert (
        got["evidence"] == [f"hub:message:{tid}"]
        and got["state"] == "draft"
        and "draft" in got["label"]
    )
    assert got["decisions"] and got["decisions"][-1].startswith(
        "decision number 6"
    )  # the latest are kept
    card = {k: got[k] for k in ("title", "problem", "decisions", "evidence", "derived_from")}
    assert estimate_tokens(card) <= cards.CARD_TOKENS
    assert "BODYONLYLINE" not in json.dumps(got) and "OPENLINE" not in json.dumps(got)


@pytest.mark.parametrize(
    "kw",
    [
        {"body": "Index the Deen notes"},
        {"body": "Tidy up\nthis is private to Ayman"},
        {"body": "Rotate it\ntoken ahk_" + "a" * 30},
        {"lines": [("DECISION", "keep the salah times local")]},
        {"lines": [("ASSUMPTION", "personal folder only")]},
        {"purpose": "Ayman's confidential matters"},
    ],
    ids=[
        "deen",
        "private-in-body",
        "a-secret",
        "deen-in-ledger",
        "personal-in-ledger",
        "private-team",
    ],
)
async def test_private_deen_and_secret_tasks_never_become_cards(hub, kw):
    alpha, room = await team(hub, "alpha", "w1", kw.pop("purpose", "build things"))
    tid = await done(hub, alpha, room, "w1", **kw)
    assert sum((await cards.sync(hub.db)).values()) == 0
    await refused(cards.get(hub.db, ctx("w1"), tid), 404)


async def test_tasks_outside_a_team_room_never_become_cards(hub):
    alpha, room = await team(hub, "alpha", "w1")
    await done(hub, alpha, "room-general", "w1")  # a team task posted somewhere else
    tid, _ = await add_message(hub, "w1", room=room, body=BODY, kind="task", task=True)  # no team
    async with hub.db.write() as c:
        await c.execute("UPDATE tasks SET state='completed' WHERE message_id=?", (tid,))
        await c.execute("UPDATE rooms SET kind='dm' WHERE id=?", (room,))
    await done(hub, alpha, room, "w1")  # the owner's DM, or any DM
    assert sum((await cards.sync(hub.db)).values()) == 0


async def test_only_the_team_sees_its_cards_and_a_second_success_validates(hub):
    alpha, room = await team(hub, "alpha", "w1")
    beta, room_b = await team(hub, "beta", "w2")
    first = await done(hub, alpha, room, "w1")
    other = await done(hub, beta, room_b, "w2")  # the same words in another team do not validate it
    q = "the inbox pagination test is failing again"
    got = await cards.find(hub.db, ctx("w1"), q)
    assert [c["id"] for c in got] == [first] and got[0]["state"] == "draft"
    assert set(got[0]) == {
        "id",
        "title",
        "state",
        "derived_from",
        "tokens",
        "label",
    }  # headers only
    assert await cards.find(hub.db, ctx("w1"), q, validated_only=True) == []
    await refused(cards.get(hub.db, ctx("w1"), other), 404)
    await hub.make("cloud", "external")
    assert await cards.find(hub.db, ctx("cloud", "external"), q) == []
    assert {c["id"] for c in await cards.find(hub.db, OWNER, q, k=10)} == {first, other}
    second = await done(hub, alpha, room, "w1", body="Fix another flaky inbox pagination test")
    got = await cards.find(hub.db, ctx("w1"), q, k=10)
    assert {c["id"]: c["state"] for c in got} == {first: "validated", second: "validated"}
    assert await cards.find(hub.db, ctx("w1"), "unrelated words entirely") == []


async def test_only_ayman_accepts_or_rejects_and_a_card_follows_its_task(hub):
    alpha, room = await team(hub, "alpha", "w1")
    tid = await done(hub, alpha, room, "w1")
    await refused(cards.decide_card(hub.db, ctx("w1"), tid, "validated"), 403)
    assert (await cards.decide_card(hub.db, OWNER, tid, "validated"))["state"] == "validated"
    assert (await cards.get(hub.db, ctx("w1"), tid))["state"] == "validated"
    async with (
        hub.db.write() as c
    ):  # reopened: no card until it is completed again, whatever the store says
        await c.execute("UPDATE tasks SET state='working' WHERE message_id=?", (tid,))
    cards._last_sync[await cards.store_path(hub.db)] = 1e12  # noqa: SLF001  no sync in between
    await refused(cards.get(hub.db, ctx("w1"), tid), 404)
    cards._last_sync.clear()  # noqa: SLF001
    async with hub.db.write() as c:
        await c.execute("UPDATE tasks SET state='completed' WHERE message_id=?", (tid,))
    await cards.decide_card(hub.db, OWNER, tid, "rejected")
    await refused(cards.get(hub.db, ctx("w1"), tid), 404)
    assert (await cards.sync(hub.db))["rejected"] == 1  # it stays rejected


async def test_off_by_default(hub, monkeypatch):
    monkeypatch.delenv("BRAIN_CASE_CARDS")
    token = await hub.make("w9")
    r = await hub.client.get("/v1/agents/me/cards?q=anything", headers=hub.h(token))
    assert r.status_code == 404
    monkeypatch.setenv("BRAIN_CASE_CARDS", "1")
    assert (await hub.client.get("/v1/agents/me/cards?q=anything", headers=hub.h(token))).json()[
        "cards"
    ] == []
    assert (await hub.client.post("/v1/cards/x/accept", headers=hub.h(token))).status_code == 403
