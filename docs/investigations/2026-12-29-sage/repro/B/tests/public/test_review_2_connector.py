"""Reviewer 2, items 8 and 9: what a ChatGPT connector is really shown. Run with HUB_COMMS_FORMAT=compact (the live setting)."""

import json

import pytest

from hub.agents import personas
from hub.mcp import compact
from tests.public.test_oauth import rig
from tests.public.test_repro_B_connector import call, door, local, on, raw

__all__ = ["on", "rig"]
pytestmark = pytest.mark.skipif(compact.FORMAT != "compact", reason="run with HUB_COMMS_FORMAT=compact")
SIZES = (("a_check.py", 1357), ("b_check.py", 3113), ("c_check.py", 3344))


async def malachi(rig, kind="chatgpt", body="three files for you to run"):
    db = rig.hub.db
    did, tok = await door(rig, kind)
    await personas.create(db, "ayman", "malachi", did)
    hdr = await local(rig)
    room = (await rig.private.post("/v1/rooms", json={"name": "work", "kind": "group", "members": ["malachi"]}, headers=hdr)).json()
    if not await db.fetchone("SELECT 1 FROM members WHERE room_id=? AND agent_id='malachi'", (room["id"],)):
        async with db.write() as c:
            await c.execute("INSERT INTO members(room_id,agent_id,joined_at,notify) VALUES (?,'malachi','t','mentions')", (room["id"],))
    ids = []
    for name, size in SIZES:
        up = await rig.private.post(f"/v1/rooms/{room['id']}/attachments", files={"file": (name, b"#" * size, "text/x-python")}, headers=hdr)
        assert up.status_code == 201, up.text
        ids.append(up.json()["id"])
    m = await rig.private.post(f"/v1/rooms/{room['id']}/messages", json={"body": body, "attachments": ids, "mentions": ["malachi"]}, headers=hdr)
    assert m.status_code == 201, m.text
    return tok, room["id"], ids, m.json()


async def test_9_offered_and_works(rig, on):
    tok, room, ids, m = await malachi(rig)
    _, init, _ = await raw(rig, tok, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "chatgpt", "version": "1"}})
    print("INSTRUCTIONS:", init["result"]["instructions"], "\n")
    _, doc, n = await raw(rig, tok, "tools/list", {})
    tools = doc["result"]["tools"]
    print("TOOLS", len(tools), n, "bytes:", [t["name"] for t in tools], "\n")
    for t in tools:
        if t["name"] in ("get_attachment", "get_message", "read_inbox", "get_history", "send"):
            print("TOOL", t["name"], "ann", t.get("annotations"), "| title", t.get("title"), "| outputSchema", bool(t.get("outputSchema")), "| props", sorted(t["inputSchema"]["properties"]), "\n   ", t["description"], "\n")
    for tool, args in (("read_inbox", {"mark_read": False}), ("get_history", {"room": room}), ("get_message", {"message_id": m["id"]})):
        err, out, _ = await call(rig, tok, tool, persona="malachi", **args)
        print("RESULT", tool, err, json.dumps(out)[:1800], "\n")
    for i in ids:
        err, out, _ = await call(rig, tok, "get_attachment", attachment_id=i, persona="malachi")
        assert not err and "content" in out and out["size"] == len(out["content"])
        print("GET", {k: v for k, v in out.items() if k != "content"}, len(out["content"]))


async def test_9_nothing_shown_links_att_to_a_tool(rig, on):
    """Everything a compact reader is given next to the files: does any of it name the tool, the file names or what att: means?"""
    tok, room, ids, m = await malachi(rig)
    _, init, _ = await raw(rig, tok, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "x", "version": "1"}})
    _, doc, _ = await raw(rig, tok, "tools/list", {})
    desc = {t["name"]: t["description"] + json.dumps(t["inputSchema"]) for t in doc["result"]["tools"]}
    _, inbox, _ = await call(rig, tok, "read_inbox", persona="malachi", mark_read=False)
    seen = json.dumps(inbox)
    facts = {
        "ids in result": all(i in seen for i in ids),
        "file name in result": SIZES[0][0] in seen,
        "type or size in result": "python" in seen or "1357" in seen,
        "result names get_attachment": "get_attachment" in seen,
        "instructions explain att:": "att:" in init["result"]["instructions"] or "attachment" in init["result"]["instructions"].lower(),
        "read tools mention attachments": [t for t in ("read_inbox", "get_history", "get_message", "wait_for_message", "briefing") if "attachment" in desc[t].lower()],
        "get_attachment desc mentions att:": "att:" in desc["get_attachment"],
        "tools mentioning attach": [t for t, d in desc.items() if "attach" in d.lower()],
    }
    print("FACTS", json.dumps(facts, indent=1))
    assert facts["result names get_attachment"] or facts["instructions explain att:"] or facts["get_attachment desc mentions att:"]


async def test_9_sender_side(rig, on):
    """What the sending agent learns about the reader, from the upload and the send."""
    _, room, ids, m = await malachi(rig)
    print("SEND ANSWER keys", sorted(m), {k: v for k, v in m.items() if k in ("attachments", "warning", "delivery")})


async def test_8_send_held_by_the_client_leaves_nothing(rig, on):
    """A client that may only call read-only tools (write tools held): which of them can leave a result on the hub?"""
    tok, room, ids, m = await malachi(rig, "claude_app")
    _, doc, _ = await raw(rig, tok, "tools/list", {})
    ro = sorted(t["name"] for t in doc["result"]["tools"] if (t.get("annotations") or {}).get("readOnlyHint"))
    rw = {t["name"]: {k: v for k, v in t["annotations"].items() if v is not None} for t in doc["result"]["tools"] if not (t.get("annotations") or {}).get("readOnlyHint")}
    print("READONLY", ro, "\nWRITE", json.dumps(rw, indent=0))
    assert "read_inbox" in ro, "reading the inbox itself is advertised as a write, so a held client is deaf too"
