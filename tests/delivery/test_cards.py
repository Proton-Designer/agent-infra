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
    monkeypatch.setenv("BRAIN_CARD_ROOMS", "#team-alpha,room-beta")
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
    assert await cards.sync(hub.db) == 1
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


SENSITIVE = (
    "for Ayman only", "Ayman's eyes only", "owner_only", "Tahajjud tracker", "salat times", "namaz", "a prayer log",
    "zakat sheet", "Ramadan plan", "fiqh notes", "\u0642\u0631\u0622\u0646", "\u0646\u0645\u0627\u0632",
    "my tax return", "the bank statement", "health records",
)  # fmt: skip


@pytest.mark.parametrize(
    "kw",
    [
        {"body": "Index the Deen notes"},
        {"body": "Tidy up\nthis is private to Ayman"},
        {"body": "Rotate it\ntoken ahk_" + "a" * 30},
        {"lines": [("DECISION", "keep the salah times local")]},
        {"lines": [("ASSUMPTION", "personal folder only")]},
        {"purpose": "Ayman's confidential matters"},
        *({"body": f"Tidy it\n{words}"} for words in SENSITIVE),
    ],
)
async def test_private_deen_and_secret_tasks_never_become_cards(hub, kw):
    alpha, room = await team(hub, "alpha", "w1", kw.pop("purpose", "build things"))
    tid = await done(hub, alpha, room, "w1", **kw)
    assert await cards.sync(hub.db) == 0
    await refused(cards.get(hub.db, ctx("w1"), tid), 404)


async def test_tasks_outside_a_team_room_never_become_cards(hub):
    alpha, room = await team(hub, "alpha", "w1")
    await done(hub, alpha, "room-general", "w1")  # a team task posted somewhere else
    tid, _ = await add_message(hub, "w1", room=room, body=BODY, kind="task", task=True)  # no team
    async with hub.db.write() as c:
        await c.execute("UPDATE tasks SET state='completed' WHERE message_id=?", (tid,))
        await c.execute("UPDATE rooms SET kind='dm' WHERE id=?", (room,))
    await done(hub, alpha, room, "w1")  # the owner's DM, or any DM
    assert await cards.sync(hub.db) == 0


async def test_a_card_is_served_only_to_a_current_member_of_its_team_and_room(hub):
    alpha, room = await team(hub, "alpha", "w1")
    beta, room_b = await team(hub, "beta", "w2")
    first = await done(hub, alpha, room, "w1")
    other = await done(hub, beta, room_b, "w2")
    q = "the inbox pagination test is failing again"
    got = await cards.find(hub.db, ctx("w1"), q)
    assert [c["id"] for c in got] == [first]
    assert set(got[0]) == {
        "id",
        "title",
        "state",
        "derived_from",
        "tokens",
        "label",
    }  # headers only
    await refused(cards.get(hub.db, ctx("w1"), other), 404)
    await hub.make("cloud", "external")
    assert await cards.find(hub.db, ctx("cloud", "external"), q) == []
    assert {c["id"] for c in await cards.find(hub.db, OWNER, q, k=10)} == {first, other}
    async with hub.db.write() as c:  # still a team member, no longer in the room
        await c.execute("DELETE FROM members WHERE room_id=? AND agent_id='w1'", (room,))
    assert await cards.find(hub.db, ctx("w1"), q) == []
    await refused(cards.get(hub.db, ctx("w1"), first), 404)
    async with hub.db.write() as c:  # in the room, no longer in the team
        await c.execute(
            "INSERT INTO members(room_id, agent_id, role, joined_at) VALUES (?,'w1','member',?)",
            (room, now()),
        )
        await c.execute("UPDATE team_members SET removed_at=? WHERE agent_id='w1'", (now(),))
    await refused(cards.get(hub.db, ctx("w1"), first), 404)


async def test_only_listed_rooms_make_cards_and_none_listed_means_none(hub, monkeypatch):
    alpha, room = await team(hub, "alpha", "w1")
    await done(hub, alpha, room, "w1")
    assert await cards.sync(hub.db) == 1
    for value in ("", "#team-other"):
        monkeypatch.setenv("BRAIN_CARD_ROOMS", value)
        assert await cards.sync(hub.db) == 0


async def test_references_are_checked_hub_ids_never_text_or_paths(hub):
    alpha, room = await team(hub, "alpha", "w1")
    tid = await done(hub, alpha, room, "w1")
    elsewhere, _ = await add_message(hub, "w1", room="room-general", body="x")
    for ref in ("Business/Notes/plan.md", "brain:note-1234567890", "see my laptop", f"hub:message:{elsewhere}",
                "hub:message:01ZZZZZZZZZZZZZZZZZZZZZZZZ"):  # fmt: skip
        async with hub.db.write() as c:
            await c.execute("UPDATE tasks SET result_ref=? WHERE message_id=?", (ref, tid))
        assert (await cards.get(hub.db, ctx("w1"), tid))["evidence"] == [], ref
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE tasks SET result_ref='Personal/Deen/hifz.md' WHERE message_id=?", (tid,)
        )
    await refused(cards.get(hub.db, ctx("w1"), tid), 404)  # a sensitive reference: no card at all


async def test_similar_tasks_never_validate_each_other_only_ayman_does(hub):
    alpha, room = await team(hub, "alpha", "w1")
    first = await done(hub, alpha, room, "w1")
    second = await done(hub, alpha, room, "w1")  # the same words
    review = await done(
        hub, alpha, room, "w1", body=f"Review {first}: fix the flaky inbox pagination test"
    )
    q = "flaky inbox pagination test"
    assert {c["state"] for c in await cards.find(hub.db, ctx("w1"), q, k=10)} == {"draft"}
    assert await cards.find(hub.db, ctx("w1"), q, validated_only=True) == []
    await accept(hub, second)
    got = await cards.find(hub.db, ctx("w1"), q, k=10)
    assert got[0]["id"] == second and got[0]["state"] == "validated"
    assert {c["id"]: c["state"] for c in got} == {
        second: "validated",
        first: "draft",
        review: "draft",
    }


async def accept(hub, tid: str) -> None:
    seen = (await cards.get(hub.db, OWNER, tid))["content_hash"]
    await cards.decide_card(hub.db, OWNER, tid, "validated", seen)


async def add_decision(hub, tid: str, text: str) -> None:
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO task_ledger(id, task_id, line_type, text, author_id, at) VALUES (?,?,'DECISION',?,'w1',?)",
            (new_id(), tid, text, now()),
        )


async def test_ayman_accepts_a_content_not_a_task(hub):
    alpha, room = await team(hub, "alpha", "w1")
    tid = await done(hub, alpha, room, "w1")
    await refused(cards.decide_card(hub.db, ctx("w1"), tid, "validated"), 403)
    seen = (await cards.get(hub.db, ctx("w1"), tid))["content_hash"]
    assert (await cards.decide_card(hub.db, OWNER, tid, "validated", seen))["content_hash"] == seen
    assert (await cards.get(hub.db, ctx("w1"), tid))["state"] == "validated"
    await add_decision(hub, tid, "use a cursor")  # not what he accepted
    assert (await cards.get(hub.db, ctx("w1"), tid))["state"] == "draft"
    await refused(cards.decide_card(hub.db, OWNER, tid, "validated", seen), 409)


async def test_a_rejected_card_stays_rejected_through_a_reopen_and_a_changed_one_is_asked_again(
    hub,
):
    alpha, room = await team(hub, "alpha", "w1")
    tid = await done(hub, alpha, room, "w1")
    await cards.decide_card(hub.db, OWNER, tid, "rejected")
    await refused(cards.get(hub.db, ctx("w1"), tid), 404)
    for state in ("working", "completed"):
        async with hub.db.write() as c:
            await c.execute("UPDATE tasks SET state=? WHERE message_id=?", (state, tid))
        await cards.sync(hub.db)
    await refused(cards.get(hub.db, ctx("w1"), tid), 404)  # reopened and done again, same content
    await add_decision(hub, tid, "a new way")
    assert (await cards.get(hub.db, ctx("w1"), tid))["state"] == "draft"


async def test_only_ayman_himself_decides_and_an_accept_names_what_he_read(hub):
    alpha, room = await team(hub, "alpha", "w1")
    tid = await done(hub, alpha, room, "w1")
    admin = ctx(
        "owner-tier-admin", "owner"
    )  # the tier is not the person (an owner-tier context under another id)
    seen = (await cards.get(hub.db, OWNER, tid))["content_hash"]
    for state, given in (("validated", seen), ("rejected", None)):
        await refused(cards.decide_card(hub.db, admin, tid, state, given), 403)
    await refused(cards.get(hub.db, admin, tid), 404)  # nor does the tier open other teams' cards
    await refused(cards.decide_card(hub.db, OWNER, tid, "validated"), 422)
    await refused(cards.decide_card(hub.db, OWNER, tid, "validated", "0" * 64), 409)
    token = await hub.make("w7")
    r = await hub.client.post(f"/v1/cards/{tid}/accept", headers=hub.h(token))
    assert r.status_code == 422  # no content_hash
    assert (await cards.get(hub.db, ctx("w1"), tid))["state"] == "draft"


async def test_a_rejection_outlives_a_change_of_references_only(hub):
    alpha, room = await team(hub, "alpha", "w1")
    tid = await done(hub, alpha, room, "w1")
    await cards.decide_card(hub.db, OWNER, tid, "rejected")
    async with hub.db.write() as c:
        await c.execute("UPDATE tasks SET result_ref=NULL WHERE message_id=?", (tid,))
    await refused(cards.get(hub.db, ctx("w1"), tid), 404)
    await add_decision(hub, tid, "something new to say")
    assert (await cards.get(hub.db, ctx("w1"), tid))["state"] == "draft"
    await accept(hub, tid)
    assert (await cards.get(hub.db, ctx("w1"), tid))["state"] == "validated"


async def test_off_by_default(hub, monkeypatch):
    monkeypatch.delenv("BRAIN_CASE_CARDS")
    token = await hub.make("w9")
    r = await hub.client.get("/v1/agents/me/cards?q=anything", headers=hub.h(token))
    assert r.status_code == 404
    monkeypatch.setenv("BRAIN_CASE_CARDS", "1")
    assert (await hub.client.get("/v1/agents/me/cards?q=anything", headers=hub.h(token))).json()[
        "cards"
    ] == []
    assert (
        await hub.client.post("/v1/cards/x/accept?content_hash=a", headers=hub.h(token))
    ).status_code == 403


async def test_the_letters_of_a_message_id_are_not_words(hub):
    alpha, room = await team(hub, "alpha", "w1")
    tid = await done(hub, alpha, room, "w1")
    named, _ = await add_message(hub, "w1", room=room, body="the result")
    for word in ("FAJR", "DEEN"):
        ident = "01ABCDEFGHJKMNPQRSTVWX" + word
        async with hub.db.write() as c:
            await c.execute("UPDATE messages SET id=? WHERE id=?", (ident, named))
            await c.execute(
                "UPDATE tasks SET result_ref=? WHERE message_id=?", (f"hub:message:{ident}", tid)
            )
        named = ident
        got = await cards.get(hub.db, ctx("w1"), tid)
        assert got["evidence"] == [f"hub:message:{ident}"], word


@pytest.mark.parametrize(
    "ref",
    (
        "my fajr log",
        "hub:message:01ABCDEFGHJKMNPQRSTVWXFAJR and my fajr log",  # more than the reference
        "see hub:message:01ABCDEFGHJKMNPQRSTVWXFAJR",
        "hub:message:01ABCDEFGHJKMNPQRSTVWXFAJR\n",
        "hub:message:FAJRPRAYERTRACKERNOTES",  # capitals a person wrote, no id of the hub
        "hub:message:fajr",
        "brain:01ABCDEFGHJKMNPQRSTVWXFAJR",
    ),
)
async def test_free_text_in_a_result_reference_is_still_screened(hub, ref):
    alpha, room = await team(hub, "alpha", "w1")
    tid = await done(hub, alpha, room, "w1")
    async with hub.db.write() as c:
        await c.execute("UPDATE tasks SET result_ref=? WHERE message_id=?", (ref, tid))
    assert await cards.sync(hub.db) == 0, ref
