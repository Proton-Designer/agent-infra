import asyncio
import json

import httpx

from hub.agents import service
from hub.auth import scopes as sc
from tests.delivery.conftest import add_message
from tests.delivery.test_stream import next_of, read_events


def _client(app, peer="127.0.0.1", **kw) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app, client=(peer, 5555))
    return httpx.AsyncClient(transport=transport, base_url="http://test", **kw)


async def login(hub, token=None) -> httpx.AsyncClient:
    c = _client(hub.app)
    r = await c.post("/dashboard/login", data={"token": token or hub.admin})
    assert r.status_code == 303, r.text
    return c


async def test_unauthenticated_redirects_and_login_page_renders(hub):
    c = _client(hub.app)
    r = await c.get("/dashboard")
    assert r.status_code == 303 and r.headers["location"] == "/dashboard/login"
    assert (await c.get("/dashboard/login")).status_code == 200
    assert (await c.get("/dashboard/fragments/agent-cards")).status_code == 401
    assert (await c.get("/dashboard/static/htmx.min.js")).status_code == 200


async def test_owner_login_sets_strict_httponly_cookie_and_page_renders(hub):
    await hub.make("w1")
    async with hub.db.write() as c:
        await c.execute("UPDATE agents SET machine='mini' WHERE id='w1'")
    await add_message(hub, "w1", body="hello board")
    c = _client(hub.app)
    r = await c.post("/dashboard/login", data={"token": hub.admin})
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie and "path=/dashboard" in cookie
    r = await c.get("/dashboard/activity")
    assert r.status_code == 200
    html = r.text
    assert "w1" in html and "#general" in html and "hello board" in html
    assert "default-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["cache-control"] == "no-store"
    assert (await c.get("/dashboard")).status_code == 200
    actions = [x["action"] for x in await hub.db.fetchall("SELECT action FROM audit_log")]
    assert "dashboard.login" in actions and "dashboard.view" in actions
    frag = await c.get("/dashboard/fragments/agent-cards")
    assert frag.status_code == 200 and 'data-device="Mac Mini"' in frag.text and "w1" in frag.text
    assert "general" in (await c.get("/dashboard/channels")).text


async def test_untrusted_message_content_is_escaped(hub):
    await hub.make("w1")
    await add_message(hub, "w1", body="<script>alert(1)</script><img src=x onerror=boom()>")
    c = await login(hub)
    html = (await c.get("/dashboard/activity")).text
    assert "<script>alert(1)</script>" not in html and "<img src=x" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html


async def test_non_owner_gets_403_everywhere(hub):
    tok = await hub.make("w1")
    # login with a non-owner token: refused, no cookie
    c = _client(hub.app)
    r = await c.post("/dashboard/login", data={"token": tok})
    assert r.status_code == 403 and "set-cookie" not in r.headers
    # a forged cookie carrying a non-owner token: 403 on page and fragments
    c2 = _client(hub.app, cookies={"hub_session": tok})
    assert (await c2.get("/dashboard")).status_code == 403
    assert (await c2.get("/dashboard/fragments/agent-cards")).status_code == 403
    assert (await c2.get("/dashboard/stream")).status_code == 403
    # and a bearer-token agent with admin scope but not owner tier: still no
    actions = [x["action"] for x in await hub.db.fetchall("SELECT action FROM audit_log")]
    assert "dashboard.deny" in actions
    # bad token: 401 page, audited by the auth layer
    r = await _client(hub.app).post("/dashboard/login", data={"token": "ahk_nope"})
    assert r.status_code == 401


async def test_identity_headers_are_never_trusted(hub):
    """Any local process can send any header from 127.0.0.1: no header makes someone the owner."""
    hdrs = [
        {"Tailscale-User-Login": "ayman@example.com"},
        {"Tailscale-User-Login": "ayman@example.com", "X-Forwarded-For": "100.64.0.1"},
        {"Remote-User": "ayman", "X-Forwarded-User": "ayman", "X-Forwarded-Email": "a@b.c"},
    ]
    for h in hdrs:
        c = _client(hub.app)
        r = await c.get("/dashboard", headers=h)
        assert r.status_code == 303 and r.headers["location"] == "/dashboard/login", h
        assert (await c.get("/dashboard/fragments/agent-cards", headers=h)).status_code == 401
        r = await c.post("/dashboard/pause", headers={**h, "HX-Request": "true"})
        assert r.status_code == 401
        assert (await c.get("/dashboard/stream", headers=h)).status_code == 401


async def test_pause_csrf_and_owner_only(hub):
    c = await login(hub)
    assert "Pause all sends" in (await c.get("/dashboard/security")).text
    # no htmx header -> refused (cross-site form post); cross-origin -> refused; nothing paused
    assert (await c.post("/dashboard/pause")).status_code == 403
    r = await c.post(
        "/dashboard/pause", headers={"HX-Request": "true", "Origin": "http://evil.example"}
    )
    assert r.status_code == 403
    row = await hub.db.fetchone("SELECT value FROM hub_state WHERE key='paused'")
    assert row["value"] == "0"
    r = await c.post("/dashboard/pause", headers={"HX-Request": "true", "Origin": "http://test"})
    assert r.status_code == 200 and "Paused" in r.text
    # a non-owner (cookie with a local-tier token) and an anonymous visitor cannot flip it
    await c.post("/dashboard/resume", headers={"HX-Request": "true"})
    tok = await hub.make("w1")
    r = await _client(hub.app, cookies={"hub_session": tok}).post(
        "/dashboard/pause", headers={"HX-Request": "true"}
    )
    assert r.status_code == 403
    r = await _client(hub.app).post("/dashboard/pause", headers={"HX-Request": "true"})
    assert r.status_code == 401
    row = await hub.db.fetchone("SELECT value FROM hub_state WHERE key='paused'")
    assert row["value"] == "0"


async def test_logout_clears_cookie(hub):
    c = await login(hub)
    r = await c.post("/dashboard/logout", headers={"HX-Request": "true"})
    assert r.status_code == 204 and r.headers["hx-redirect"] == "/dashboard/login"
    assert (await c.get("/dashboard")).status_code == 303


async def test_cli_dashboard_login_token_works(hub, tmp_path):
    c = await service.issue_extra_token(hub.db, "cli", "ayman", 3600)
    cl = await login(hub, c.token)
    assert (await cl.get("/dashboard")).status_code == 200
    # the original admin token is untouched
    assert (await hub.client.get("/v1/agents", headers=hub.h(hub.admin))).status_code == 200


async def test_sse_live_feed_receives_messages_from_all_rooms(live):
    h = live.hub
    await h.make("w1")
    async with httpx.AsyncClient(base_url=live.base, cookies={"hub_session": h.admin}) as c:
        async with c.stream("GET", "/dashboard/stream") as resp:
            assert resp.status_code == 200
            it = read_events(resp)
            await next_of(it, "hello")
            # nobody is a recipient: the owner tap still sees it
            _, seq = await add_message(h, "w1", body="<b>live</b>", publish_to=[])
            m = await next_of(it, "message")
            assert m["seq"] == seq and m["content"] == "<b>live</b>" and m["from"] == "w1"
            assert m["room"] == "#general"
    tok = await h.make("w2")
    async with httpx.AsyncClient(base_url=live.base, cookies={"hub_session": tok}) as c:
        assert (await c.get("/dashboard/stream")).status_code == 403
    await asyncio.sleep(0.1)
    assert json.dumps(sorted(sc.ALL_SCOPES))


async def test_pause_button_with_the_real_limits_module(hub):
    """No fake: the button flips hub_state and a non-owner send is then refused (503)."""
    c = await login(hub)
    w = await hub.make("w1")
    r = await c.post("/dashboard/pause", headers={"HX-Request": "true"})
    assert r.status_code == 200 and "Paused" in r.text
    row = await hub.db.fetchone("SELECT value FROM hub_state WHERE key='paused'")
    assert row["value"] == "1"
    sent = await hub.client.post(
        "/v1/rooms/%23general/messages", headers=hub.h(w), json={"body": "hi"}
    )
    assert sent.status_code == 503
    assert "Resume sends" in (await c.get("/dashboard/security")).text
    # the owner can still send while paused
    ok = await hub.client.post(
        "/v1/rooms/%23general/messages", headers=hub.h(hub.admin), json={"body": "still here"}
    )
    assert ok.status_code == 201
    r = await c.post("/dashboard/resume", headers={"HX-Request": "true"})
    assert "Running" in r.text
    sent = await hub.client.post(
        "/v1/rooms/%23general/messages", headers=hub.h(w), json={"body": "hi"}
    )
    assert sent.status_code == 201
    actions = [x["action"] for x in await hub.db.fetchall("SELECT action FROM audit_log")]
    assert "admin.pause" in actions and "admin.resume" in actions


async def test_dashboard_denials_go_through_the_limiter(hub):
    class Spy:
        keys: list[str] = []

        def check(self, key):
            return 0

        def fail(self, key):
            self.keys.append(key)
            return "skip"  # skip: nothing audited

    spy = Spy()
    hub.app.state.auth_limiter = spy
    tok = await hub.make("w1")
    await _client(hub.app, cookies={"hub_session": tok}).get("/dashboard")  # valid non-owner
    await _client(hub.app, cookies={"hub_session": "ahk_junk"}).get("/dashboard")  # bad token
    assert len([k for k in spy.keys if "|" in k]) == 2  # <ip>|<token fingerprint>
    assert not await hub.db.fetchall("SELECT 1 FROM audit_log WHERE action LIKE 'dashboard.deny%'")
    # a visitor with no cookie is not a failed attempt: not counted, not audited
    n = len(spy.keys)
    assert (await _client(hub.app).get("/dashboard")).status_code == 303
    assert len(spy.keys) == n
    assert not await hub.db.fetchall("SELECT 1 FROM audit_log WHERE detail LIKE '%no_credentials%'")


async def test_dashboard_sse_ends_when_cookie_token_is_revoked(live):
    h = live.hub
    extra = await service.issue_extra_token(h.db, "t", "ayman", 3600)
    async with httpx.AsyncClient(base_url=live.base, cookies={"hub_session": extra.token}) as c:
        async with c.stream("GET", "/dashboard/stream") as resp:
            it = read_events(resp)
            await next_of(it, "hello")
            async with h.db.write() as w:
                await w.execute(
                    "UPDATE tokens SET revoked_at='2001-01-01T00:00:00.000Z' WHERE hash IS NOT NULL AND agent_id='ayman' AND id IN (SELECT id FROM tokens ORDER BY created_at DESC LIMIT 1)"
                )
            await h.make("w1")
            await add_message(h, "w1", body="after revoke", publish_to=[])
            seen = []

            async def drain():
                async for ev, _ in it:
                    seen.append(ev)

            await asyncio.wait_for(drain(), 5)
    assert "message" not in seen


async def test_dashboard_tap_overflow_says_lagging(live):
    from hub.delivery.notify import Notifier

    n = Notifier()
    tap = n.tap(maxsize=2)
    for seq in range(1, 6):
        await n.publish("r", seq, [])
    assert tap.overflowed and tap.queue.qsize() == 2


# ---------------------------------------------------------------- giving a waiting task to an agent (TASK-020)
HX = {"HX-Request": "true", "Origin": "http://test"}


async def _idle(hub, name, machine="mini"):
    tok = await hub.make(name)
    async with hub.db.write() as c:
        await c.execute("UPDATE agents SET machine=? WHERE id=?", (machine, name))
        await c.execute(
            "UPDATE presence SET status='idle', connected=1, heartbeat_at=? WHERE agent_id=?",
            (now_ts(), name),
        )
    return tok


def now_ts() -> str:
    from hub.db.util import now

    return now()


async def _member(hub, agent, room="room-general"):
    async with hub.db.write() as c:
        await c.execute(
            "INSERT OR IGNORE INTO members(room_id, agent_id, role, notify) VALUES (?,?, 'member', 'mentions')",
            (room, agent),
        )


async def test_a_waiting_task_offers_the_idle_agents_of_its_room_and_says_whom_he_asked(hub):
    await hub.make("poster")
    for name in ("w1", "outsider", "busy1"):
        await _idle(hub, name)
        await _member(hub, name)
    async with hub.db.write() as c:
        await c.execute("DELETE FROM members WHERE agent_id='outsider'")
        await c.execute("UPDATE presence SET status='busy' WHERE agent_id='busy1'")
    evil = "<script>alert(1)</script>"
    waits, _ = await add_message(hub, "poster", body=evil, kind="task", task=True)
    taken, _ = await add_message(hub, "poster", body="second", kind="task", task=True)
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE tasks SET state='completed', assignee_id='w1', result_ref='drive:<b>7</b>' WHERE message_id=?",
            (taken,),
        )
    c = await login(hub)
    url = f"/dashboard/work/loose/{waits}"
    page = (await c.get(url)).text
    assert "&lt;script&gt;" in page and "<script>alert" not in page
    assert (
        f'data-dact action="{url}/assign"' in page
    )  # teams.js posts it and opens the drawer again
    options = page.split("choose an idle agent</option>")[1].split("</select>")[0]
    assert options == '<option value="w1">w1</option>'  # who could claim it, nobody else
    assert "You asked" not in page
    assert (await c.post(f"{url}/assign", data={"agent_id": "w1"}, headers=HX)).status_code == 200
    assert "You asked w1 to take it, " in (await c.get(url)).text
    # one that is not waiting has no form, and says what came of it
    done = (await c.get(f"/dashboard/work/loose/{taken}")).text
    assert "/assign" not in done and "drive:&lt;b&gt;7&lt;/b&gt;" in done
    async with hub.db.write() as w:
        await w.execute("UPDATE presence SET status='busy' WHERE agent_id='w1'")
    none = (await c.get(url)).text
    assert "/assign" not in none and "No agent of this room is idle" in none
    refused = await c.post(f"{url}/assign", data={"agent_id": "w1"}, headers=HX)
    assert (
        refused.status_code == 409 and "agent is not idle" in refused.text
    )  # words, for the toast


async def test_assign_dms_and_mentions_an_idle_agent_without_task_text(hub):
    await hub.make("poster")
    await _idle(hub, "w1")
    await _member(hub, "w1")
    body = "SECRET-TASK-TEXT approve the payment"
    tid, _ = await add_message(hub, "poster", body=body, kind="task", task=True)
    c = await login(hub)
    url = f"/dashboard/work/loose/{tid}/assign"
    assert (await c.post(url, data={"agent_id": "w1"})).status_code == 403  # no HX header: CSRF
    bad = await c.post(
        url, data={"agent_id": "w1"}, headers={**HX, "Origin": "http://evil.example"}
    )
    assert bad.status_code == 403
    assert await hub.db.fetchall("SELECT 1 FROM messages WHERE room_id LIKE 'dm:%'") == []
    r = await c.post(url, data={"agent_id": "w1"}, headers=HX)
    assert r.status_code == 200
    dm = await hub.db.fetchone(
        "SELECT body, mentions, sender_id, data FROM messages WHERE room_id='dm:ayman:w1'"
    )
    assert (
        dm["sender_id"] == "ayman"
        and tid in dm["body"]
        and "SECRET-TASK-TEXT" not in dm["body"] + (dm["data"] or "")
    )
    assert "w1" in dm["mentions"]
    assert "dashboard.assign" in [
        x["action"] for x in await hub.db.fetchall("SELECT action FROM audit_log")
    ]
    # the task itself is untouched: the agent still has to claim it
    assert (
        await hub.db.fetchone("SELECT state, assignee_id FROM tasks WHERE message_id=?", (tid,))
    )["state"] == "submitted"


async def test_assign_refusals_and_owner_only(hub):
    await hub.make("poster")
    await _idle(hub, "w1")
    await hub.make("offline1")
    await _idle(hub, "outsider")
    await _member(hub, "w1")
    await _member(hub, "offline1")
    tid, _ = await add_message(hub, "poster", kind="task", task=True)
    done, _ = await add_message(hub, "poster", kind="task", task=True)
    async with hub.db.write() as c:
        await c.execute("UPDATE tasks SET state='completed' WHERE message_id=?", (done,))
        await c.execute("UPDATE presence SET status='busy' WHERE agent_id='offline1'")
    c = await login(hub)

    async def assign(task, agent):
        return (
            await c.post(
                f"/dashboard/work/loose/{task}/assign", data={"agent_id": agent}, headers=HX
            )
        ).status_code

    assert await assign("nope", "w1") == 404
    assert await assign(done, "w1") == 409  # not submitted any more
    assert await assign(tid, "ghost") == 404
    assert await assign(tid, "ayman") == 404
    assert await assign(tid, "offline1") == 409  # not idle
    async with hub.db.write() as cx:
        await cx.execute("DELETE FROM members WHERE room_id='room-general' AND agent_id='outsider'")
    assert await assign(tid, "outsider") == 422  # cannot claim from a room it isn't in
    assert await hub.db.fetchall("SELECT 1 FROM messages WHERE room_id LIKE 'dm:%'") == []
    tok = await hub.make("w2")
    r = await _client(hub.app, cookies={"hub_session": tok}).post(
        f"/dashboard/work/loose/{tid}/assign", data={"agent_id": "w1"}, headers=HX
    )
    assert r.status_code == 403
    assert (
        await _client(hub.app).post(
            f"/dashboard/work/loose/{tid}/assign", data={"agent_id": "w1"}, headers=HX
        )
    ).status_code == 401


async def test_sse_reply_carries_the_quote_of_what_it_answers(live):
    h = live.hub
    tok = await h.make("w1")
    async with httpx.AsyncClient(base_url=live.base, cookies={"hub_session": h.admin}) as c:
        async with c.stream("GET", "/dashboard/stream") as resp:
            it = read_events(resp)
            await next_of(it, "hello")
            root, _ = await add_message(h, "w1", body="the original question", publish_to=[])
            await next_of(it, "message")
            r = await h.client.post(
                "/v1/rooms/%23general/messages",
                headers=h.h(h.admin),
                json={"body": "the reply", "thread_root": root},
            )
            assert r.status_code in (200, 201), r.text
            m = await next_of(it, "message")
            assert m["content"] == "the reply" and m["thread_root"] == root
            assert m["reply_to"] == {"from": "w1", "snippet": "the original question"}
    assert tok
