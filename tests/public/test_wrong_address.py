"""A slip in a room's address, or a forgotten persona: it works, or the answer says what to do."""

from __future__ import annotations

import pytest

from tests.public.connector import KINDS, call, door, local, on, raw
from tests.public.test_oauth import rig

__all__ = ["on", "rig"]


async def world(rig, kind="claude_app"):
    did, tok = await door(rig, kind, "duet-persona")
    hdr = await local(rig)
    ids = {}
    for name, who in (("tenure-duet", "duet-persona"), ("secret", None)):
        r = await rig.private.post("/v1/rooms", json={"name": name, "kind": "group"}, headers=hdr)
        ids[name] = r.json()["id"]
        if who:
            async with rig.hub.db.write() as c:
                await c.execute(
                    "INSERT INTO members(room_id,agent_id,joined_at,notify) VALUES (?,?,'t','mentions')",
                    (ids[name], who),
                )
    for where in ("dm/duet-persona", "rooms/tenure-duet"):
        r = await rig.private.post(f"/v1/{where}/messages", json={"body": "hi"}, headers=hdr)
        assert r.status_code == 201, r.text
    return did, tok, hdr, ids


@pytest.mark.parametrize("kind", KINDS)
async def test_every_way_to_write_a_rooms_address_reaches_it(rig, on, kind):
    _, tok, _, ids = await world(rig, kind)
    room, dm = ids["tenure-duet"], "dm:duet-persona:tenure"
    for ref, want in {
        "tenure-duet": room, "#tenure-duet": room, "Tenure-Duet": room, " #TENURE-DUET ": room, room: room, room.lower(): room,
        dm: dm, "dm:tenure:duet-persona": dm, "DM:Tenure:Duet-Persona": dm,
    }.items():  # fmt: skip
        for tool, args in (
            ("get_history", {}),
            ("read_inbox", {"mark_read": False}),
            ("wait_for_message", {"timeout_s": 0, "mark_read": False}),
        ):
            err, got = await call(rig, tok, tool, room=ref, persona="duet-persona", **args)
            assert not err and [m["content"] for m in got["messages"]] == ["hi"], (tool, ref, got)
        err, _ = await call(rig, tok, "send", room=ref, text="result", persona="duet-persona")
        assert not err, ref
        last = await rig.hub.db.fetchone(
            "SELECT id, room_id FROM messages ORDER BY seq DESC LIMIT 1"
        )
        assert last["room_id"] == want, ref
        async with rig.hub.db.write() as c:
            await c.execute("DELETE FROM messages WHERE id=?", (last["id"],))


async def test_an_unknown_room_is_answered_with_the_callers_own_rooms_and_no_others(rig, on):
    _, tok, _, _ = await world(rig)
    for tool, args in (
        ("get_history", {}),
        ("send", {"text": "x"}),
        ("read_inbox", {}),
    ):
        err, said = await call(rig, tok, tool, room="tenure duet", persona="duet-persona", **args)
        assert err and "404: room not found" in said and "You are duet-persona" in said, tool
        assert (
            "tenure-duet" in said and "dm:duet-persona:tenure" in said and "secret" not in said
        ), tool
    # one that exists and is not the caller's stays refused as before, whatever the spelling
    err, said = await call(rig, tok, "send", room="#Secret", text="x", persona="duet-persona")
    assert err and "403: not a member" in said


async def test_two_rooms_that_differ_in_the_sign_are_never_mixed_up(rig, on):
    _, _, hdr, _ = await world(rig)
    for name, kind in (("lab", "group"), ("#lab", "channel")):
        r = await rig.private.post("/v1/rooms", json={"name": name, "kind": kind}, headers=hdr)
        assert r.status_code == 201, r.text
    for ref, kind in (
        ("LAB", "group"),
        ("%23LAB", "channel"),
        ("lab", "group"),
        ("%23lab", "channel"),
    ):
        sent = (
            await rig.private.post(f"/v1/rooms/{ref}/messages", json={"body": "x"}, headers=hdr)
        ).json()
        row = await rig.hub.db.fetchone("SELECT kind FROM rooms WHERE id=?", (sent["room_id"],))
        assert row["kind"] == kind, ref


async def test_a_forgotten_persona_is_named(rig, on):
    did, tok, _, _ = await world(rig)
    for tool, args in (("send", {"room": "tenure-duet", "text": "x"}), ("get_history", {"room": "tenure-duet"}), ("get_history", {"room": "nope"})):  # fmt: skip
        err, said = await call(rig, tok, tool, **args)
        assert err and "named no persona" in said and did in said and "`persona`" in said, said
        assert (
            "duet-persona" not in said
        )  # its name is in its own Instructions: a lost chat is not handed somebody's
    err, sent = await call(rig, tok, "send", to_agent="tenure", text="result")
    assert not err and "named no persona" in sent["warning"] and did in sent["warning"]
    err, sent = await call(
        rig, tok, "send", to_agent="tenure", text="result", persona="duet-persona"
    )
    assert not err and "warning" not in sent


async def test_a_connector_without_personas_hears_nothing_of_them(rig, on):
    _, tok = await door(rig, "chatgpt")
    await local(rig)
    err, sent = await call(rig, tok, "send", to_agent="tenure", text="hi")
    assert not err and "warning" not in sent
    err, said = await call(rig, tok, "get_history", room="nope")
    assert err and "persona" not in said


async def test_a_voice_connector_has_its_three_tools_on_the_public_endpoint_too(rig):
    from hub.mcp.voice import VOICE_TOOLS

    did, tok = await door(rig, "voice")
    _, doc, _ = await raw(rig, tok, "tools/list", {})
    assert [t["name"] for t in doc["result"]["tools"]] == list(VOICE_TOOLS)
    await local(rig)
    err, sent = await call(rig, tok, "send", to_agent="tenure", text="hi")
    assert not err and sent["seq"]
    for tool in ("get_history", "claim_task", "leave"):
        err, _ = await call(rig, tok, tool, room="#ops", message_id="x")
        assert err, tool
        row = await rig.hub.db.fetchone("SELECT detail FROM audit_log ORDER BY rowid DESC LIMIT 1")
        assert "no such tool here" in row["detail"], tool
