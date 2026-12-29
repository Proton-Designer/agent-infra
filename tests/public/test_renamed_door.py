"""DOOR-ID-NEUTRAL: after `agent set-id` the slot keeps its slug ("sage") and address. A token from before, a refresh with it and a
new sign-in all land on the new id, with the personas behind it; no second `cloud-sage` is made."""

from __future__ import annotations

import json

import pytest

from hub.agents import personas
from hub.agents import service as agents
from hub.agents.rename import rename
from tests.public.test_cloud_slots import bearer, mk, signin
from tests.public.test_oauth import ORIGIN
from tests.public.test_oauth_auto_approve import CLAUDE, make_rig

OLD, NEW = "cloud-sage", "claude-chats-2"


@pytest.fixture
async def rig(tmp_path, monkeypatch):
    monkeypatch.setenv("HUB_CHAT_KEYS", "1")
    try:
        async for r in make_rig(tmp_path, None):
            yield r
    finally:
        personas.configure(False)


async def who(rig, tok: dict, **kw) -> dict:
    """`whoami` over the slot's own address (its tokens work nowhere else)."""
    r = await rig.client.post(
        "/a/sage/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "whoami", "arguments": kw}},
        headers=bearer(tok),
    )  # fmt: skip
    assert r.status_code == 200, r.text
    text = r.text
    if r.headers["content-type"].startswith("text/event-stream"):
        text = next(x[6:] for x in text.splitlines() if x.startswith("data: ") and len(x) > 10)
    res = json.loads(text)["result"]
    assert not res.get("isError"), res
    return json.loads(res["content"][0]["text"])


async def refreshed(rig, tok: dict) -> dict:
    r = await rig.client.post(
        "/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": tok["refresh_token"], "client_id": CLAUDE},
    )  # fmt: skip
    assert r.status_code == 200, r.text
    return r.json()


async def test_a_renamed_door_signs_in_again_as_itself(rig):
    db = rig.hub.db
    address = f"{ORIGIN}/a/{await mk(rig, 'Sage')}/mcp"
    tok = await signin(rig, address)
    # as on the live hub: the door's shown name was made neutral before the personas were registered
    await agents.rename_connector(db, "ayman", OLD, "Claude chats · account 2 (unnamed)")
    for name in ("sage", "hub-cloud"):
        await personas.create(db, "ayman", name, OLD, f"{name} chat")
    await rename(db, "cli", OLD, NEW)

    async def lands(t: dict) -> None:
        assert (await who(rig, t))["connector_id"] == NEW
        for name in ("sage", "hub-cloud"):
            me = await who(rig, t, persona=name)
            assert (me["id"], me["parent_id"]) == (name, NEW)

    assert address.endswith("/a/sage/mcp")
    await lands(tok)  # the token from before
    await lands(await refreshed(rig, tok))  # a refresh with the refresh token from before
    await lands(
        await signin(rig, address)
    )  # removed and added again: a new sign-in on the same slot
    ids = [
        r["id"] for r in await db.fetchall("SELECT id FROM agents WHERE id IN (?,?)", (OLD, NEW))
    ]
    assert ids == [NEW]
    slot = await db.fetchone("SELECT agent_id FROM cloud_slots WHERE slug='sage'")
    assert slot is not None and slot["agent_id"] == NEW
    grants = await db.fetchall("SELECT DISTINCT agent_id FROM oauth_grants WHERE slot='sage'")
    assert [g["agent_id"] for g in grants] == [NEW]
