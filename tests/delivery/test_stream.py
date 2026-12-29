import asyncio
import json
from typing import Any

import httpx
import websockets

from hub.agents import service
from hub.messages import forward
from tests.delivery.conftest import add_message


async def read_events(resp: httpx.Response):
    """Yield (event, data) from an SSE response."""
    event, data = None, None
    async for line in resp.aiter_lines():
        if line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            data = json.loads(line[5:].strip())
        elif line == "" and event is not None:
            yield event, data
            event, data = None, None


async def next_of(it, kind: str, timeout: float = 5) -> Any:  # noqa: ASYNC109
    async def go():
        async for ev, data in it:
            if ev == kind:
                return data
        raise AssertionError(f"stream ended before a {kind} event")

    return await asyncio.wait_for(go(), timeout)


async def test_sse_receives_message_event(live):
    h = live.hub
    a, _ = await h.make("a"), await h.make("b")
    async with h.client.stream("GET", "/v1/stream", headers=h.h(a)) as resp:
        assert resp.status_code == 200
        it = read_events(resp)
        hello = await next_of(it, "hello")
        assert hello["agent_id"] == "a"
        assert await forward.has_read(h.db, "a") and not await forward.has_read(h.db, "b")
        _, seq = await add_message(h, "b", body="over sse", publish_to=["a"])
        env = await next_of(it, "message")
        assert env["content"] == "over sse" and env["seq"] == seq
        assert env["trust"] == "untrusted_peer_content" and env["from"]["id"] == "b"


async def test_sse_requires_auth_and_scope(live):
    h = live.hub
    assert (await h.client.get("/v1/stream")).status_code == 401
    ext = await h.make("x", tier="external", scopes=["hub:send"])
    assert (await h.client.get("/v1/stream", headers=h.h(ext))).status_code == 403


async def test_sse_replays_backlog_since(live):
    h = live.hub
    a, _ = await h.make("a"), await h.make("b")
    _, s1 = await add_message(h, "b", body="one")
    await add_message(h, "b", body="two")
    async with h.client.stream("GET", f"/v1/stream?since={s1}", headers=h.h(a)) as resp:
        it = read_events(resp)
        env = await next_of(it, "message")
        assert env["content"] == "two"  # one is at/below the cursor
    # Last-Event-ID works as the cursor too
    async with h.client.stream(
        "GET", "/v1/stream", headers={**h.h(a), "Last-Event-ID": "0"}
    ) as resp:
        it = read_events(resp)
        assert (await next_of(it, "message"))["content"] == "one"


async def test_sse_does_not_leak_other_rooms(live):
    h = live.hub
    a, _ = await h.make("a"), await h.make("b")
    async with h.db.write() as c:
        await c.execute(
            "INSERT INTO rooms(id,name,kind,created_by,created_at,post_policy,invite_policy)"
            " VALUES ('secret','#secret','group','b','t','all','members')"
        )
        await c.execute("INSERT INTO members(room_id,agent_id,joined_at) VALUES ('secret','b','t')")
    async with h.client.stream("GET", "/v1/stream", headers=h.h(a)) as resp:
        it = read_events(resp)
        await next_of(it, "hello")
        # notifier is told (wrongly) that `a` has seq in a room it is not in: content must not flow
        await add_message(h, "b", room="secret", body="private", publish_to=["a"])
        _, s2 = await add_message(h, "b", body="public", publish_to=["a"])
        env = await next_of(it, "message")
        assert env["content"] == "public" and env["seq"] == s2


async def test_websocket_stream_and_heartbeat(live):
    h = live.hub
    a, _ = await h.make("a"), await h.make("b")
    url = f"ws://127.0.0.1:{live.port}/v1/ws"
    async with websockets.connect(url, additional_headers=h.h(a)) as ws:
        hello = json.loads(await asyncio.wait_for(ws.recv(), 5))
        assert hello["event"] == "hello"
        await add_message(h, "b", body="over ws", publish_to=["a"])
        while True:  # own presence frames may precede the message
            frame = json.loads(await asyncio.wait_for(ws.recv(), 5))
            if frame["event"] != "presence":
                break
        assert frame["event"] == "message" and frame["data"]["content"] == "over ws"
        await ws.send(json.dumps({"type": "heartbeat"}))
        row = await h.db.fetchone(
            "SELECT connected, connection_kind FROM presence WHERE agent_id='a'"
        )
        assert (row["connected"], row["connection_kind"]) == (1, "ws")
    await asyncio.sleep(0.3)
    row = await h.db.fetchone("SELECT connected FROM presence WHERE agent_id='a'")
    assert row["connected"] == 0


async def test_websocket_rejects_bad_token(live):
    url = f"ws://127.0.0.1:{live.port}/v1/ws"
    try:
        async with websockets.connect(url, additional_headers={"Authorization": "Bearer ahk_bad"}):
            raise AssertionError("handshake should have failed")
    except websockets.exceptions.InvalidStatus as e:
        assert e.response.status_code in (401, 403)


async def test_task_update_message_and_event(live):
    h = live.hub
    poster, worker = await h.make("poster"), await h.make("worker")
    mid, _ = await add_message(h, "poster", kind="task", task=True)
    async with h.client.stream("GET", "/v1/stream", headers=h.h(poster)) as resp:
        it = read_events(resp)
        await next_of(it, "hello")
        r = await h.client.post(f"/v1/tasks/{mid}/claim", headers=h.h(worker))
        assert r.status_code == 200
        env = await next_of(it, "message")
        assert env["kind"] == "task_update" and env["from"]["id"] == "worker"
        assert (
            env["thread_root"] == mid and env["content"] == "task working" and env["data"] is None
        )
        ev = await next_of(it, "task_update")
        assert ev["message_id"] == mid and ev["state"] == "working"
        r = await h.client.put(
            f"/v1/tasks/{mid}",
            headers=h.h(worker),
            json={"state": "completed", "note": "done", "result_ref": "note:x"},
        )
        assert r.status_code == 200
        env = await next_of(it, "message")
        assert env["content"] == "task completed: done" and env["data"] == {"result_ref": "note:x"}
    # also in the room history for everyone via inbox
    inbox = (await h.client.get("/v1/inbox", headers=h.h(poster))).json()["messages"]
    assert [m["kind"] for m in inbox if m["kind"] == "task_update"] == [
        "task_update",
        "task_update",
    ]


async def test_dropped_streams_do_not_wedge_the_db(live):
    """Regression: a client dropping mid-stream must never leave the shared connection in a txn."""
    h = live.hub
    a = await h.make("a")
    for _ in range(15):
        async with h.client.stream("GET", "/v1/stream", headers=h.h(a)) as resp:
            it = read_events(resp)
            await next_of(it, "hello")
    row = None
    for _ in range(400):  # each dropped stream says so once; how soon is the machine's load
        row = await h.db.fetchone("SELECT connected FROM presence WHERE agent_id='a'")
        if row["connected"] == 0:
            break
        await asyncio.sleep(0.05)
    assert row is not None and row["connected"] == 0
    # a write after all the cancellations still works
    r = await h.client.put("/v1/agents/me/status", headers=h.h(a), json={"status": "busy"})
    assert r.status_code == 200


async def test_overflowed_stream_sends_resync_with_last_seq_then_ends(hub, monkeypatch):
    """A slow consumer must be told to resync, never silently miss messages."""
    from hub.auth.deps import AuthContext
    from hub.delivery import stream as stream_mod

    monkeypatch.setattr(stream_mod, "QUEUE_MAX", 3)  # own presence takes one slot
    await hub.make("a")
    await hub.make("b")
    row = await hub.db.fetchone(
        "SELECT token_id FROM (SELECT t.id AS token_id FROM tokens t WHERE t.agent_id='a')"
    )
    ctx = AuthContext(
        "a", "sdk_worker", "local", "permanent", None, frozenset({"hub:read"}), row["token_id"]
    )
    gen = stream_mod.frames(
        hub.db, hub.app.state.notifier, hub.app.state.presence, ctx, "sse", None
    )
    assert (await gen.__anext__())[1] == "hello"
    seqs = []
    for i in range(6):  # nobody is reading: the queue (presence + 2 messages) overflows
        _, s = await add_message(hub, "b", body=f"m{i}", publish_to=["a"])
        seqs.append(s)
    got = []
    async for _fid, event, data in gen:
        got.append((event, data))
    events = [e for e, _ in got]
    assert events == ["presence", "message", "message", "resync"]  # then the stream ended
    last_delivered = got[2][1]["seq"]
    assert got[3][1]["last_seq"] == last_delivered == seqs[1]
    # reconnecting with ?since=last_seq recovers everything that was dropped
    gen2 = stream_mod.frames(
        hub.db, hub.app.state.notifier, hub.app.state.presence, ctx, "sse", last_delivered
    )
    assert (await gen2.__anext__())[1] == "hello"
    replay = [(await gen2.__anext__())[2]["seq"] for _ in range(4)]
    assert replay == seqs[2:]
    await gen2.aclose()


async def test_revoked_agent_stream_ends(live):
    h = live.hub
    a = await h.make("a")
    await h.make("b")
    async with h.client.stream("GET", "/v1/stream", headers=h.h(a)) as resp:
        it = read_events(resp)
        await next_of(it, "hello")
        await service.revoke(h.db, "t", "a")
        await add_message(h, "b", body="after revoke", publish_to=["a"])
        events = []

        async def drain():
            async for ev, _ in it:
                events.append(ev)

        await asyncio.wait_for(drain(), 5)  # the stream closes on its own
    assert "message" not in events


async def test_ws_heartbeat_throttled_and_garbage_tolerated(live):
    h = live.hub
    a = await h.make("a")
    url = f"ws://127.0.0.1:{live.port}/v1/ws"
    async with websockets.connect(url, additional_headers=h.h(a)) as ws:
        await asyncio.wait_for(ws.recv(), 5)  # hello
        await ws.send("not json")
        old = "2000-01-01T00:00:00.000Z"  # a known past value: no same-millisecond ties
        async with h.db.write() as c:
            await c.execute("UPDATE presence SET heartbeat_at=? WHERE agent_id='a'", (old,))
        before = old
        for _ in range(5):
            await ws.send(json.dumps({"type": "heartbeat"}))
        await asyncio.sleep(0.4)
        mid = (await h.db.fetchone("SELECT heartbeat_at FROM presence WHERE agent_id='a'"))[
            "heartbeat_at"
        ]
        await ws.send(json.dumps({"type": "heartbeat"}))
        await asyncio.sleep(0.3)
        after = (await h.db.fetchone("SELECT heartbeat_at FROM presence WHERE agent_id='a'"))[
            "heartbeat_at"
        ]
        assert mid > before  # the first beat is applied
        assert after == mid  # later beats inside 30 s do not touch the db


async def test_resync_without_since_points_at_connect_time_not_zero(hub, monkeypatch):
    from hub.auth.deps import AuthContext
    from hub.delivery import stream as stream_mod

    monkeypatch.setattr(stream_mod, "QUEUE_MAX", 1)
    await hub.make("a")
    await hub.make("b")
    for i in range(3):
        await add_message(hub, "b", body=f"old{i}")
    top = (await hub.db.fetchone("SELECT MAX(seq) AS s FROM messages"))["s"]
    row = await hub.db.fetchone("SELECT id FROM tokens WHERE agent_id='a'")
    ctx = AuthContext(
        "a", "sdk_worker", "local", "permanent", None, frozenset({"hub:read"}), row["id"]
    )
    gen = stream_mod.frames(
        hub.db, hub.app.state.notifier, hub.app.state.presence, ctx, "sse", None
    )
    hello = await gen.__anext__()
    assert hello[2]["last_seq"] == top  # never 0: history is not replayed
    for i in range(3):  # queue (1 slot, taken by own presence) overflows before anything is read
        await add_message(hub, "b", body=f"new{i}", publish_to=["a"])
    got = [(e, d) async for _id, e, d in gen]
    assert got[-1][0] == "resync" and got[-1][1]["last_seq"] == top
