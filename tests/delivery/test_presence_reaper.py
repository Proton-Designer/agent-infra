from hub.agents import service
from hub.auth import scopes as sc
from hub.auth.tokens import in_seconds
from hub.delivery.presence import Presence
from hub.delivery.reaper import reap_once
from tests.delivery.conftest import add_message

PAST = "2000-01-01T00:00:00.000Z"


def _app(h):
    return h.app


async def status_of(h, token, agent_id):
    rows = (await h.client.get("/v1/agents", headers=h.h(token))).json()
    return next(r for r in rows if r["id"] == agent_id)["presence"]["status"]


async def test_status_heartbeat_and_offline_after_120s(hub):
    a = await hub.make("a")
    assert await status_of(hub, a, "a") == "offline"
    r = await hub.client.put(
        "/v1/agents/me/status", headers=hub.h(a), json={"status": "busy", "task": "x"}
    )
    assert r.status_code == 200
    assert await status_of(hub, a, "a") == "busy"
    assert (
        await hub.client.put("/v1/agents/me/status", headers=hub.h(a), json={"status": "offline"})
    ).status_code == 422
    # no stream and a stale heartbeat -> offline
    async with hub.db.write() as c:
        await c.execute("UPDATE presence SET heartbeat_at=? WHERE agent_id='a'", (PAST,))
    assert await status_of(hub, a, "a") == "offline"
    offline = (await hub.client.get("/v1/agents?status=offline", headers=hub.h(a))).json()
    assert "a" in {r["id"] for r in offline}
    assert "a" not in {
        r["id"] for r in (await hub.client.get("/v1/agents?status=busy", headers=hub.h(a))).json()
    }
    # a heartbeat brings it back (idle), and sweep_stale flips stale rows in the db
    assert (await hub.client.post("/v1/agents/me/heartbeat", headers=hub.h(a))).status_code == 200
    assert await status_of(hub, a, "a") == "busy"  # heartbeat revives it with its last status
    async with hub.db.write() as c:
        await c.execute("UPDATE presence SET heartbeat_at=? WHERE agent_id='a'", (PAST,))
    swept = await _app(hub).state.presence.sweep_stale()
    assert "a" in swept and "ayman" not in swept
    row = await hub.db.fetchone("SELECT status FROM presence WHERE agent_id='a'")
    assert row["status"] == "offline"


async def test_connected_agent_is_not_offline_despite_old_heartbeat(hub):
    a = await hub.make("a")
    p: Presence = _app(hub).state.presence
    await p.connect("a", "sse")
    async with hub.db.write() as c:
        await c.execute("UPDATE presence SET heartbeat_at=? WHERE agent_id='a'", (PAST,))
    assert await status_of(hub, a, "a") == "idle"
    assert "a" not in await p.sweep_stale()
    await p.disconnect("a")


async def test_presence_event_broadcast(hub):
    a = await hub.make("a")
    n = _app(hub).state.notifier
    sub = n.subscribe("a")
    await hub.client.put("/v1/agents/me/status", headers=hub.h(a), json={"status": "blocked"})
    ev = sub.queue.get_nowait()
    assert ev[0] == "presence" and ev[1]["status"] == "blocked" and ev[1]["agent_id"] == "a"
    assert ev[1]["trust"] == "untrusted_peer_content"  # task/eta are agent-written free text
    # public/external identities do not receive presence at all
    pub = n.subscribe("a", "public")
    await hub.client.put("/v1/agents/me/status", headers=hub.h(a), json={"status": "idle"})
    assert pub.queue.empty()


async def _session(hub, parent="ayman"):
    return await service.spawn_session(
        hub.db, parent, frozenset(sc.ALL_SCOPES), machine="m", project="p"
    )


async def test_reaper_expires_child_with_parent(hub):
    sess = await _session(hub)
    child = await service.create_child(hub.db, sess.id, "kid", None)
    async with hub.db.write() as c:
        await c.execute("UPDATE agents SET expires_at=? WHERE id=?", (PAST, sess.id))
    reaped = await reap_once(hub.db, _app(hub).state.notifier)
    assert set(reaped) == {sess.id, child.id}
    for t in (sess.token, child.token):
        assert (await hub.client.get("/v1/agents", headers=hub.h(t))).status_code == 401
    rows = await hub.db.fetchall(
        "SELECT agent_id FROM members WHERE agent_id IN (?,?)", (sess.id, child.id)
    )
    assert rows == []
    # "left (expired)" system message in #general for the session, sent by `system`
    msgs = await hub.db.fetchall(
        "SELECT sender_id, kind, body FROM messages WHERE room_id='room-general' ORDER BY seq"
    )
    assert {(m["sender_id"], m["kind"], m["body"]) for m in msgs} == {
        ("system", "system", f"agent {sess.id} left (expired)"),
        ("system", "system", f"agent {child.id} left (expired)"),
    }
    assert await reap_once(hub.db, _app(hub).state.notifier) == []  # idempotent


async def test_reaper_orphan_child_of_revoked_parent(hub):
    sess = await _session(hub)
    child = await service.create_child(hub.db, sess.id, "kid", None)
    async with hub.db.write() as c:  # parent revoked out-of-band (no cascade done)
        await c.execute("UPDATE agents SET revoked_at=? WHERE id=?", (PAST, sess.id))
    assert await reap_once(hub.db, _app(hub).state.notifier) == [child.id]


async def test_reaper_forwards_unread_dms_to_parent_or_ayman(hub):
    await hub.make("sender")
    sess = await _session(hub)  # parent = ayman
    dm = f"dm:{sess.id}:sender"
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO rooms(id,name,kind,created_by,created_at,post_policy,invite_policy)"
            " VALUES (?,NULL,'dm','sender','t','all','admins')",
            (dm,),
        )
        for a in ("sender", sess.id):
            await c.execute(
                "INSERT INTO members(room_id,agent_id,joined_at,notify) VALUES (?,?,'t','all')",
                (dm, a),
            )
    await add_message(hub, "sender", room=dm, body="please review the PR")
    async with hub.db.write() as c:
        await c.execute("UPDATE agents SET expires_at=? WHERE id=?", (PAST, sess.id))
    await reap_once(hub.db, _app(hub).state.notifier)
    # ayman receives it in his DM with `system`: sender is system, original sender in data
    inbox = (await hub.client.get("/v1/inbox", headers=hub.h(hub.admin))).json()["messages"]
    fwd = [m for m in inbox if m["kind"] == "handoff"]
    assert len(fwd) == 1
    # provenance kept: the body is only a marker; the peer's words never appear as system's own
    assert fwd[0]["from"]["id"] == "system"
    assert fwd[0]["content"] == "[forwarded, untrusted, originally from sender]"
    assert "please review the PR" not in fwd[0]["content"]
    f = fwd[0]["data"]["forwarded"]
    assert f["from"] == "sender" and f["text"] == "please review the PR" and f["message_id"]
    assert fwd[0]["data"]["for_agent"] == sess.id
    assert fwd[0]["trust"] == "untrusted_peer_content"


async def test_reaper_releases_claimed_tasks(hub):
    sess = await _session(hub)
    await hub.make("poster")
    mid, _ = await add_message(hub, "poster", kind="task", task=True)
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE tasks SET state='working', assignee_id=? WHERE message_id=?", (sess.id, mid)
        )
        await c.execute("UPDATE agents SET expires_at=? WHERE id=?", (PAST, sess.id))
    await reap_once(hub.db, _app(hub).state.notifier)
    row = await hub.db.fetchone("SELECT state, assignee_id FROM tasks WHERE message_id=?", (mid,))
    assert (row["state"], row["assignee_id"]) == ("submitted", None)


async def test_reaper_idle_session_and_protected_ids(hub):
    sess = await _session(hub)
    perm = await hub.make("perm")
    async with hub.db.write() as c:
        # never connected, last heartbeat 20 min ago
        await c.execute(
            "UPDATE presence SET heartbeat_at=?, connected=0 WHERE agent_id=?", (PAST, sess.id)
        )
        await c.execute("UPDATE presence SET heartbeat_at=? WHERE agent_id='perm'", (PAST,))
        await c.execute("UPDATE agents SET expires_at=? WHERE id IN ('ayman','system')", (PAST,))
    reaped = await reap_once(hub.db, _app(hub).state.notifier)
    assert reaped == [sess.id]  # permanent agent idle: stays; ayman/system: never reaped
    assert (await hub.client.get("/v1/agents", headers=hub.h(perm))).status_code == 200


async def test_heartbeat_extends_session_ttl(hub):
    sess = await _session(hub)
    soon = in_seconds(3600)
    async with hub.db.write() as c:
        await c.execute("UPDATE agents SET expires_at=? WHERE id=?", (soon, sess.id))
        await c.execute("UPDATE tokens SET expires_at=? WHERE agent_id=?", (soon, sess.id))
    before = (await hub.db.fetchone("SELECT expires_at FROM agents WHERE id=?", (sess.id,)))[
        "expires_at"
    ]
    await _app(hub).state.presence.heartbeat(sess.id)
    after = (await hub.db.fetchone("SELECT expires_at FROM agents WHERE id=?", (sess.id,)))[
        "expires_at"
    ]
    assert after > before  # extended to ~12 h from now
    tok = (await hub.db.fetchone("SELECT expires_at FROM tokens WHERE agent_id=?", (sess.id,)))[
        "expires_at"
    ]
    assert tok == after
    # never shortens: an expiry further out than 12 h is left alone
    far = "2099-01-01T00:00:00.000Z"
    async with hub.db.write() as c:
        await c.execute("UPDATE agents SET expires_at=? WHERE id=?", (far, sess.id))
    await _app(hub).state.presence.heartbeat(sess.id)
    assert (await hub.db.fetchone("SELECT expires_at FROM agents WHERE id=?", (sess.id,)))[
        "expires_at"
    ] == far
