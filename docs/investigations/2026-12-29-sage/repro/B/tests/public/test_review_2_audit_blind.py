"""Reviewer 2: which failed calls leave NO audit row? ('no attempt in the audit log' is the evidence used for items 8 and 9)."""

import json

import pytest

from hub.agents import personas
from hub.auth.tokens import in_seconds
from tests.public.test_oauth import MCP_HDR, rig
from tests.public.test_repro_B_connector import attach, call, door, local, on, raw

__all__ = ["on", "rig"]


async def rows(rig):
    return (await rig.hub.db.fetchone("SELECT COUNT(*) n FROM audit_log"))["n"]


async def test_failed_calls_without_a_trace(rig, on):
    db = rig.hub.db
    did, tok = await door(rig, "chatgpt")
    await personas.create(db, "ayman", "malachi", did)
    hdr = await local(rig)
    a, m = await attach(rig, hdr, "malachi", "x.py", b"print(1)", "text/x-python")
    cases = {
        "get_attachment(id=) wrong argument name": ("get_attachment", dict(id=a["id"], persona="malachi")),
        "get_attachment(message_id=)": ("get_attachment", dict(message_id=m["id"], persona="malachi")),
        "send text over 16 KB": ("send", dict(to_agent="tenure", text="x" * 16385, persona="malachi")),
        "send(message=) wrong argument name": ("send", dict(to_agent="tenure", message="hi", persona="malachi")),
        "send data as a string": ("send", dict(to_agent="tenure", text="hi", data="not json", persona="malachi")),
        "send mentions as a string": ("send", dict(to_agent="tenure", text="hi", mentions="tenure", persona="malachi")),
        "send 80 KB data": ("send", dict(to_agent="tenure", text="hi", data={"r": "x" * 80_000}, persona="malachi")),
        "unknown tool download_attachment": ("download_attachment", dict(attachment_id=a["id"])),
        "local-only tool message_status": ("message_status", dict(message_id=m["id"])),
        "read_inbox, nothing waiting (door)": ("read_inbox", {}),
        "send to an unknown agent": ("send", dict(to_agent="nobody-here", text="hi", persona="malachi")),
        "get_attachment without persona": ("get_attachment", dict(attachment_id=a["id"])),
    }
    silent = []
    for k, (tool, args) in cases.items():
        n = await rows(rig)
        err, out, _ = await call(rig, tok, tool, **args)
        left = await rows(rig) - n
        print(f"BLIND {k:42} {'ERROR' if err else 'ok':5} audit rows +{left} | {str(out)[:230]!r}")
        if err and not left:
            silent.append(k)
    n = await rows(rig)
    async with db.write() as c:
        await c.execute("UPDATE tokens SET expires_at=? WHERE audience IS NOT NULL", (in_seconds(-1),))
    code, _, _ = await raw(rig, tok, "tools/call", {"name": "send", "arguments": {"to_agent": "tenure", "text": "r"}})
    print("BLIND expired access token: HTTP", code, "audit rows +", await rows(rig) - n)
    if not await rows(rig) - n:
        silent.append("expired token 401")
    assert not silent, silent
