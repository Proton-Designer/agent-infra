"""Investigator B, items 8 and 9: a cloud connector on the PUBLIC endpoint, real OAuth audience token, real tool calls."""

import base64
import json
import mimetypes

import pytest

from hub.agents import personas, service as agents
from hub.auth.tokens import in_seconds
from hub.limits.manager import Limits
from hub.messages import attachments as att
from tests.public.test_oauth import MCP_HDR, ORIGIN, rig

__all__ = ["rig"]
KINDS = ("chatgpt", "claude_app", "gemini", "perplexity")


@pytest.fixture
def on():
    personas.configure(True)
    yield
    personas.configure(False)


async def door(rig, kind="chatgpt"):
    rid, secret, _ = await rig.start()
    aid = await rig.approve(rid, scopes=("hub:read", "hub:send", "hub:tasks"), kind=kind)
    t = (await rig.exchange(await rig.code(rid, secret))).json()
    return aid, t["access_token"]


async def raw(rig, token, method, params, path="/mcp"):
    r = await rig.client.post(
        path,
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        headers={"Authorization": f"Bearer {token}", **MCP_HDR},
    )
    text = r.text
    if "data: " in text:
        text = next(x[6:] for x in text.splitlines() if x.startswith("data: ") and len(x) > 10)
    try:
        return r.status_code, json.loads(text), len(r.content)
    except ValueError:
        return r.status_code, text, len(r.content)


async def call(rig, token, tool, **args):
    code, doc, n = await raw(rig, token, "tools/call", {"name": tool, "arguments": args})
    if code != 200 or "result" not in doc:
        return True, f"HTTP {code} {json.dumps(doc)[:200]}", n
    res = doc["result"]
    text = res["content"][0]["text"] if res.get("content") else ""
    try:
        text = json.loads(text)
    except ValueError:
        pass
    return bool(res.get("isError")), text, n


async def local(rig, name="tenure"):
    made = await agents.create_permanent(
        rig.hub.db, None, id=name, kind="claude_code", tier="local", scopes=["hub:read", "hub:send", "hub:tasks", "hub:rooms"]
    )
    return {"Authorization": f"Bearer {made.token}"}


async def attach(rig, hdr, to, name, data, mime):
    up = await rig.private.post(f"/v1/dm/{to}/attachments", files={"file": (name, data, mime)}, headers=hdr)
    assert up.status_code == 201, up.text
    m = await rig.private.post(f"/v1/dm/{to}/messages", json={"body": "file", "attachments": [up.json()["id"]]}, headers=hdr)
    assert m.status_code == 201, m.text
    return up.json(), m.json()


FILES = [  # name, bytes, mime as the uploader's own tool sets it (None = hub_channel's guess on this machine)
    ("small.txt", b"a" * 5_000, None),
    ("notes.md", b"# hi\n" * 1000, None),
    ("run.py", b"print(1)\n" * 1000, None),
    ("fix.patch", b"+x\n" * 1000, None),
    ("events.jsonl", b"{}\n" * 1000, None),
    ("conf.yaml", b"a: 1\n" * 1000, None),
    ("conf.toml", b"a = 1\n" * 1000, None),
    ("go.sh", b"echo 1\n" * 1000, None),
    ("schema.sql", b"select 1;\n" * 1000, None),
    ("log99k.txt", b"a" * 99_000, None),
    ("log120k.txt", b"a" * 120_000, None),
    ("log250k.txt", b"a" * 250_000, None),
    ("log300k.txt", b"a" * 300_000, None),
    ("shot.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 60_000, "image/png"),
    ("spec.pdf", b"%PDF-1.4 " + b"\x00" * 200_000, "application/pdf"),
    ("bundle.zip", b"PK" + b"\x00" * 2_000_000, "application/zip"),
]


@pytest.mark.parametrize("kind", KINDS)
async def test_9a_what_each_connector_gets(rig, on, kind):
    did, tok = await door(rig, kind)
    await personas.create(rig.hub.db, "ayman", "malachi", did)
    hdr = await local(rig)
    bad = []
    for name, data, mime in FILES:
        mime = mime or mimetypes.guess_type(name)[0] or "application/octet-stream"
        a, _ = await attach(rig, hdr, "malachi", name, data, mime)
        err, out, n = await call(rig, tok, "get_attachment", attachment_id=a["id"], persona="malachi")
        form = "error" if err else "text" if "content" in out else "base64" if "content_base64" in out else "nothing"
        print(f"FILE {kind:10} {name:12} {len(data):>8} B {mime:26} -> {form:7} answer {n:>7} B {out if err else ''}")
        readable = form == "text" and n < 100_000
        if not readable:
            bad.append((name, form, n))
    assert not bad, f"{len(bad)} of {len(FILES)} files not readable by a chat model: {bad}"


async def test_9b_no_persona_named_the_door_is_not_in_the_room(rig, on):
    did, tok = await door(rig)
    await personas.create(rig.hub.db, "ayman", "malachi", did)
    a, m = await attach(rig, await local(rig), "malachi", "x.txt", b"hi", "text/plain")
    err, out, _ = await call(rig, tok, "get_attachment", attachment_id=a["id"])
    print("without persona:", err, out)
    err2, out2, _ = await call(rig, tok, "get_attachment", attachment_id=m["id"], persona="malachi")
    print("message id instead of attachment id:", err2, out2)
    assert not err or "persona" in str(out), "404 'not found' for a file that exists: nothing says what to do"


async def test_9c_what_the_connector_sees_and_can_do(rig, on):
    did, tok = await door(rig)
    _, doc, _ = await raw(rig, tok, "tools/list", {})
    tools = {t["name"]: t for t in doc["result"]["tools"]}
    print("get_attachment offered:", "get_attachment" in tools, "| upload tool offered:", [t for t in tools if "upload" in t])
    from hub.mcp import compact

    env = {"seq": 1, "id": "m1", "room": "dm:a:b", "from": {"id": "tenure"}, "content": "file", "kind": "text",
           "attachments": [{"id": "A1", "name": "spec.pdf", "mime": "application/pdf", "size": 2_000_000}]}  # fmt: skip
    line = compact.render(env, "b")
    print("compact line:", line.splitlines()[0], "| explained in the rule:", "att:" in compact.RULE + compact.LEGEND)
    assert "spec.pdf" in line and [t for t in tools if "upload" in t]


async def test_9d_rest_download_is_not_public(rig, on):
    did, tok = await door(rig)
    r = await rig.client.get("/v1/attachments/01XXXXXXXXXXXXXXXXXXXXXXXX", headers={"Authorization": f"Bearer {tok}"})
    p = await rig.private.get("/v1/attachments/01XXXXXXXXXXXXXXXXXXXXXXXX", headers={"Authorization": f"Bearer {tok}"})
    print("public GET:", r.status_code, "| private GET with the connector's token:", p.status_code)
    assert r.status_code != 404 or r.json() != {"detail": "Not Found"}


async def test_9e_a_file_to_a_send_only_address_is_lost_to_its_reader(rig, on):
    from hub.messages import forward

    did, tok = await door(rig)
    for p in ("front", "reader"):
        await personas.create(rig.hub.db, "ayman", p, did)
    await forward.set_inbox(rig.hub.db, "ayman", "front", "reader", True)
    a, m = await attach(rig, await local(rig), "front", "x.txt", b"hi", "text/plain")
    _, inbox, _ = await call(rig, tok, "read_inbox", persona="reader")
    print("the reader's copy:", inbox["messages"][0]["content"] if isinstance(inbox["messages"][0], dict) else inbox["messages"][0])
    err, out, _ = await call(rig, tok, "get_attachment", attachment_id=a["id"], persona="reader")
    err2, out2, _ = await call(rig, tok, "get_message", message_id=m["id"], persona="reader")
    print("reader opens the file:", out, "| opens the original:", out2)
    assert not err


async def test_9f_a_local_agent_on_another_computer_gets_a_path_on_the_mini(rig):
    hdr = await local(rig, "tenure")
    await local(rig, "macbook-agent")
    from hub.db.conn import Database  # noqa: F401
    from tests.mcp.conftest import Env, parse

    env = Env(rig.hub.app, {})
    made = await agents.create_permanent(rig.hub.db, None, id="mb", kind="claude_code", tier="local", machine="macbook", scopes=["hub:read", "hub:send"])
    a, _ = await attach(rig, hdr, "mb", "shot.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 100, "image/png")
    env.tokens["mb"] = made.token
    async with env.session("mb") as s:
        out = parse(await s.call_tool("get_attachment", {"attachment_id": a["id"]}))
    print("local tier, machine=macbook:", sorted(out), out.get("path", "")[-60:])
    assert "content_base64" in out or "content" in out, "only a path on the hub's own disk"


# ---------------------------------------------------------------- item 8
async def test_8_a_scheduled_run_posts(rig, on):
    """What the hub does to a call from a run that is not the chat: no persona line, expired sign-in, pause, wrong room."""
    db = rig.hub.db
    did, tok = await door(rig, "claude_app")
    await personas.create(db, "ayman", "duet-persona", did)
    hdr = await local(rig)
    room = (await rig.private.post("/v1/rooms", json={"name": "work", "kind": "group", "members": ["duet-persona"]}, headers=hdr)).json()
    print("room:", {k: room.get(k) for k in ("id", "name", "detail")})
    rid = room["id"]
    if not await db.fetchone("SELECT 1 FROM members WHERE room_id=? AND agent_id='duet-persona'", (rid,)):
        async with db.write() as c:
            await c.execute("INSERT INTO members(room_id,agent_id,joined_at,notify) VALUES (?,'duet-persona','t','mentions')", (rid,))
    out = {}
    out["persona, room"] = await call(rig, tok, "send", room=rid, text="result", persona="duet-persona")
    out["no persona, room"] = await call(rig, tok, "send", room=rid, text="result")
    out["no persona, DM"] = await call(rig, tok, "send", to_agent="tenure", text="result")
    who = await db.fetchone("SELECT sender_id, room_id FROM messages WHERE body='result' ORDER BY seq DESC LIMIT 1")
    await rig.private.post("/v1/dm/duet-persona/messages", json={"body": "to duet"}, headers=hdr)
    out["no persona, inbox"] = await call(rig, tok, "read_inbox")
    await Limits.set_paused(db, "ayman", True)
    out["hub paused"] = await call(rig, tok, "send", room=rid, text="r2", persona="duet-persona")
    await Limits.set_paused(db, "ayman", False)
    async with db.write() as c:
        await c.execute("UPDATE tokens SET expires_at=? WHERE audience IS NOT NULL", (in_seconds(-1),))
    out["access token expired (1 h)"] = await call(rig, tok, "send", room=rid, text="r3", persona="duet-persona")
    for k, (err, v, _) in out.items():
        print(f"SCHED {k:28} -> {'ERROR' if err else 'ok':5} {str(v)[:210]}")
    print("SCHED the DM without persona came from:", dict(who))
    seen = await db.fetchall("SELECT kind, body FROM messages WHERE room_id='dm:ayman:system'")
    print("SCHED told the owner:", [r["body"][:80] for r in seen])


async def test_8b_chain_limits_stop_a_late_result(rig, on):
    db = rig.hub.db
    did, tok = await door(rig, "claude_app")
    await personas.create(db, "ayman", "duet-persona", did)
    hdr = await local(rig)
    for i in range(30):
        r = await rig.private.post("/v1/dm/duet-persona/messages", json={"body": f"m{i}"}, headers=hdr)
        err, out, _ = await call(rig, tok, "send", to_agent="tenure", text=f"a{i}", persona="duet-persona")
        if err or r.status_code != 201:
            print("LOOP blocked after", i, "exchanges:", r.status_code, out)
            break
    err, out, _ = await call(rig, tok, "send", to_agent="tenure", text="RESULT of the morning run", persona="duet-persona")
    print("LOOP the run's result:", err, out)
    assert not err


async def test_8c_a_cloud_routine_can_have_its_own_wake():
    from hub.delivery.wake import WakePolicy
    from tests.delivery.test_wake import POLICY, ROUTINE_URL

    assert isinstance(POLICY, WakePolicy)
    wake = {"type": "routine", "target": {"url": ROUTINE_URL, "token_item": "routine-tok"}, "min_interval_s": 60}
    POLICY.authorize(wake, tier="public", admin=True)


async def test_imp_one_chat_speaks_as_another_persona(rig, on):
    db = rig.hub.db
    did, tok = await door(rig, "claude_app")
    for p in ("duet-persona", "sage"):
        await personas.create(db, "ayman", p, did)
    await rig.private.post("/v1/dm/duet-persona/messages", json={"body": "for duet only"}, headers=await local(rig))
    a = await call(rig, tok, "read_inbox", persona="duet-persona")  # said by sage's chat
    b = await call(rig, tok, "send", to_agent="tenure", text="hi", persona="duet-persona")
    cur = await db.fetchone("SELECT last_read_seq FROM members WHERE agent_id='duet-persona' AND room_id LIKE 'dm:%'")
    row = await db.fetchone("SELECT sender_id FROM messages WHERE body='hi'")
    audit = await db.fetchone("SELECT detail FROM audit_log WHERE action='mcp.send' ORDER BY at DESC LIMIT 1")
    print("IMP", a[0], b[0], "sender:", row["sender_id"], "cursor moved to", cur["last_read_seq"], "audit:", audit["detail"])


@pytest.mark.parametrize("kind", KINDS)
async def test_9g_shape_of_the_answer(rig, on, kind):
    did, tok = await door(rig, kind)
    await personas.create(rig.hub.db, "ayman", "malachi", did)
    a, _ = await attach(rig, await local(rig), "malachi", "shot.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 3000, "image/png")
    _, doc, _ = await raw(rig, tok, "tools/call", {"name": "get_attachment", "arguments": {"attachment_id": a["id"], "persona": "malachi"}})
    res = doc["result"]
    sizes = {k: len(json.dumps(v)) for k, v in res.items()}
    print("SHAPE", kind, "keys", sizes, "content types", [c["type"] for c in res["content"]])
    assert any(c["type"] in ("image", "resource", "resource_link") for c in res["content"]), "an image goes out as text"


async def test_8d_how_send_is_advertised(rig, on):
    did, tok = await door(rig, "claude_app")
    _, doc, _ = await raw(rig, tok, "tools/list", {})
    t = {x["name"]: x.get("annotations") for x in doc["result"]["tools"]}
    print("ANN send", t["send"], "| get_attachment", t["get_attachment"])
    assert t["send"].get("destructiveHint") is False, "unset = destructive by the MCP spec default: clients ask first"


async def test_6e_reachability_words():
    from hub.agents.service import reachability

    out = {k: reachability("claude_app", json.dumps({"type": k}), "offline") for k in ("github_comment", "email", "webhook", "routine", "none")}
    print("REACH", out, "| meta_muse webhook:", reachability("meta_muse", json.dumps({"type": "webhook"}), "offline"))
    assert out["github_comment"] != out["none"], "an agent with a doorbell reads like one without"
