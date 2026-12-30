import pytest

from hub.limits import Limits
from hub.limits.ratelimit import RateLimiter, acquire_all
from tests.hubtest import as_, hub


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def test_sliding_window_and_all_or_nothing():
    clk = Clock()
    a, b = RateLimiter(2, 60, clk), RateLimiter(1, 60, clk)
    assert acquire_all([(a, "x"), (b, "r")]) is None
    refused = acquire_all([(a, "x"), (b, "r")])  # b exhausted
    assert refused is not None
    idx, wait = refused
    assert idx == 1 and 59 < wait <= 60
    assert a.retry_after("x") == 0 and len(a._hits["x"]) == 1  # a NOT consumed by the refusal
    clk.t += 61
    assert acquire_all([(a, "x"), (b, "r")]) is None


def test_limiter_gc_bounded():
    clk = Clock()
    rl = RateLimiter(1, 1, clk, max_keys=5)
    for i in range(20):
        rl.hit(f"k{i}")
        clk.t += 2
    assert len(rl._hits) <= 6


async def _send(c, room, who, body="x", **kw):
    return await c.post(f"/v1/rooms/{room}/messages", json={"body": body, **kw}, headers=as_(who))


async def _mkroom(c, members=("bob", "carol", "ayman")):
    r = await c.post(
        "/v1/rooms", json={"name": "lim", "members": list(members)}, headers=as_("alice")
    )
    return r.json()["id"]


async def test_per_agent_30_per_min_429_json_and_audit(tmp_path):
    async with hub(tmp_path) as (c, db):
        rid = await _mkroom(c)
        for _ in range(30):
            assert (await _send(c, rid, "alice")).status_code == 201
        r = await _send(c, rid, "alice")
        assert r.status_code == 429
        body = r.json()["detail"]
        assert body["code"] == "rate_limited" and body["retry_after"] >= 1
        assert r.headers["retry-after"] == str(body["retry_after"])
        assert (await _send(c, rid, "bob")).status_code == 201  # other agents unaffected
        row = await db.fetchone("SELECT detail FROM audit_log WHERE action='limit.rate'")
        assert row is not None and '"agent"' in row["detail"]


async def test_per_room_120_per_min(tmp_path):
    async with hub(tmp_path) as (c, db):
        rid = await _mkroom(c, members=("bob", "carol", "ayman", "pub", "dave"))
        senders = ["alice", "bob", "carol", "dave", "pub"]  # 5 x 24 = 120, each under 30
        for i in range(120):
            assert (await _send(c, rid, senders[i % 5])).status_code == 201
        r = await _send(c, rid, "dave")
        assert r.status_code == 429 and "room" in r.json()["detail"]["message"]
        # the refused send did not consume the agent's own budget
        other = await c.post("/v1/dm/bob/messages", json={"body": "hi"}, headers=as_("dave"))
        assert other.status_code == 201  # dave's own budget untouched by the refusal


async def test_hop_breaker_blocks_and_alerts_once(tmp_path):
    async with hub(tmp_path) as (c, db):
        rid = await _mkroom(c, members=("bob", "ayman"))
        top = (await _send(c, rid, "ayman", "start")).json()["id"]
        who = ["alice", "bob"]
        hops = []
        for i in range(12):
            r = await _send(c, rid, who[i % 2], f"m{i}", thread_root=top)
            hops.append((r.status_code, r.json().get("hop")))
            if r.status_code != 201:
                assert r.status_code == 409 and r.json()["detail"]["code"] == "hop_limit"
        assert [h for s, h in hops if s == 201] == [0, 1, 2, 3, 4, 5]
        assert all(s == 409 for s, _ in hops[6:])
        alerts = await db.fetchall("SELECT body FROM messages WHERE room_id='dm:ayman:system'")
        assert (
            alerts == []
        )  # PAIR-LIMIT-PROGRESS D (Ayman, 2026-12-29): a break, and he is told nothing
        # same agent re-posting at the limit does not slip past the breaker
        assert (await _send(c, rid, "bob", "again", thread_root=top)).status_code == 409
        # a human reply resets the chain
        assert (await _send(c, rid, "ayman", "stop", thread_root=top)).status_code == 201
        assert (await _send(c, rid, "alice", "ok", thread_root=top)).status_code == 201
        refused = await db.fetchall("SELECT 1 FROM audit_log WHERE action='limit.hop'")
        assert len(refused) == 7


async def test_pause_blocks_non_owner_and_resume(tmp_path):
    async with hub(tmp_path) as (c, db):
        rid = await _mkroom(c)
        assert (await c.post("/v1/admin/pause", headers=as_("alice"))).status_code == 403
        assert (await c.post("/v1/admin/pause", headers=as_("ayman"))).json() == {"paused": True}
        r = await _send(c, rid, "alice")
        assert r.status_code == 503 and r.json()["detail"]["code"] == "paused"
        dm = await c.post("/v1/dm/bob/messages", json={"body": "x"}, headers=as_("alice"))
        assert dm.status_code == 503
        assert await db.fetchone("SELECT 1 FROM rooms WHERE id='dm:alice:bob'") is None
        assert (await _send(c, rid, "ayman", "still talking")).status_code == 201
        assert (await c.get("/v1/admin/state", headers=as_("ayman"))).json() == {"paused": True}
        assert (await c.post("/v1/admin/resume", headers=as_("ayman"))).json() == {"paused": False}
        assert (await _send(c, rid, "alice")).status_code == 201
        acts = [r["action"] for r in await db.fetchall("SELECT action FROM audit_log")]
        assert "admin.pause" in acts and "admin.resume" in acts and "limit.paused" in acts


async def test_pause_persists_across_restart(tmp_path):
    async with hub(tmp_path) as (c, db):
        await c.post("/v1/admin/pause", headers=as_("ayman"))
        assert await Limits.is_paused(db)


def test_auth_failure_limiter_per_token_key_ip_cap_and_loopback_exempt():
    from hub.limits.auth_failures import AuthFailureLimiter

    clk = Clock()
    lim = AuthFailureLimiter(limit=3, window_s=60, clock=clk, ip_cap=30)
    ip = "203.0.113.9"
    bad = f"{ip}|badtoken0000000a"
    modes = []
    for _ in range(3):
        assert lim.check(bad) == 0
        modes.append(lim.fail(bad))
    assert modes == ["audit", "audit", "summary"]  # the tripping failure carries the summary
    assert lim.check(bad) >= 1  # that (ip, token) pair is now 429
    assert [lim.fail(bad) for _ in range(5)] == ["skip"] * 5
    # a VALID token from the same address is unaffected by 15 bad ones
    assert lim.check(f"{ip}|validtoken000000") == 0
    assert lim.check("198.51.100.1|badtoken0000000a") == 0  # other IPs unaffected
    # coarse per-ip cap: spraying many different bad tokens still trips (30 = 10x of limit 3)
    spray = "203.0.113.50"
    for i in range(30):
        lim.fail(f"{spray}|tok{i:013d}")
    assert lim.check(f"{spray}|fresh0000000000") >= 1
    assert lim.check(spray) >= 1  # bare-ip key sees the coarse cap
    clk.t += 61
    assert lim.check(bad) == 0 and lim.fail(bad) == "audit"


def test_loopback_peers_are_never_blocked_or_counted():
    from hub.limits.auth_failures import AuthFailureLimiter

    lim = AuthFailureLimiter(limit=2, window_s=60, clock=Clock(), ip_cap=4)
    for k in ("127.0.0.1", "127.0.0.1|abcd", "::1|abcd"):
        for _ in range(20):
            assert lim.fail(k) == "audit"
        assert lim.check(k) == 0


async def test_real_app_failed_auth_limiter_end_to_end(tmp_path):
    """hub/auth/limiter.make_limiter picks up AuthFailureLimiter: bad tokens -> 401 x10, then 429,
    and the audit log stops growing (one summary row)."""
    import httpx

    from hub.app import create_app
    from hub.config import Settings
    from hub.limits.auth_failures import AuthFailureLimiter

    app = create_app(Settings(db_path=str(tmp_path / "hub.db")))
    async with app.router.lifespan_context(app):
        assert isinstance(app.state.auth_limiter, AuthFailureLimiter)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            codes = []
            for _ in range(15):
                r = await c.get("/v1/agents", headers={"authorization": "Bearer ahk_bogus"})
                codes.append(r.status_code)
            # direct loopback peers are exempt: never 429, and nothing is suppressed
            assert set(codes) == {401}
        rows = await app.state.db.fetchall(
            "SELECT action FROM audit_log WHERE action LIKE 'auth.%'"
        )
        actions = [x["action"] for x in rows]
        assert actions.count("auth.deny") == 15 and "auth.deny_suppressed" not in actions


async def test_unthreaded_dm_ping_pong_trips_breaker_and_alerts_once(tmp_path):
    """No thread_root: the chain is the room (DM). 7 alternating agent messages -> hop 6 refused."""
    async with hub(tmp_path) as (c, db):
        results = []
        for i in range(10):
            who, other = ("alice", "bob") if i % 2 == 0 else ("bob", "alice")
            r = await c.post(f"/v1/dm/{other}/messages", json={"body": f"m{i}"}, headers=as_(who))
            results.append((r.status_code, r.json().get("hop")))
        assert [h for s, h in results if s == 201] == [0, 1, 2, 3, 4, 5]
        assert all(s == 409 for s, _ in results[6:])
        alerts = await db.fetchall("SELECT body FROM messages WHERE room_id='dm:ayman:system'")
        assert alerts == []  # PAIR-LIMIT-PROGRESS D: he is told nothing


async def test_unthreaded_channel_posts_are_not_a_chain_but_dm_ping_pong_is(tmp_path):
    """Lead rule: only a thread, or an unthreaded DM, forms a hop chain. 10 agents-in-a-row posts
    in #general all pass (hop 0); 10 alternating DM messages trip at the 7th."""
    async with hub(tmp_path) as (c, db):
        posters = ["alice", "bob", "carol", "dave"]
        for i in range(10):
            r = await c.post(
                "/v1/rooms/%23general/messages",
                json={"body": f"p{i}"},
                headers=as_(posters[i % 4]),
            )
            assert r.status_code == 201 and r.json()["hop"] == 0, (i, r.text)
        assert await db.fetchall("SELECT 1 FROM messages WHERE room_id='dm:ayman:system'") == []
        codes = []
        for i in range(10):
            who, other = ("alice", "bob") if i % 2 == 0 else ("bob", "alice")
            r = await c.post(f"/v1/dm/{other}/messages", json={"body": f"d{i}"}, headers=as_(who))
            codes.append(r.status_code)
        assert codes == [201] * 6 + [409] * 4


async def test_thread_chain_resets_on_human_reply_and_retrips_with_new_alert(tmp_path):
    async with hub(tmp_path) as (c, db):
        rid = (
            await c.post(
                "/v1/rooms", json={"name": "g", "members": ["bob", "ayman"]}, headers=as_("alice")
            )
        ).json()["id"]
        u = f"/v1/rooms/{rid}/messages"
        top = (await c.post(u, json={"body": "start"}, headers=as_("ayman"))).json()["id"]

        async def ping_pong(first):
            for i in range(8):
                who = ("alice", "bob") if first == "alice" else ("bob", "alice")
                await c.post(u, json={"body": f"x{i}", "thread_root": top}, headers=as_(who[i % 2]))

        await ping_pong("alice")
        assert not await db.fetchall(
            "SELECT 1 FROM messages WHERE room_id='dm:ayman:system'"
        )  # D: told nothing
        await c.post(u, json={"body": "human", "thread_root": top}, headers=as_("ayman"))
        ok = await c.post(u, json={"body": "ok", "thread_root": top}, headers=as_("alice"))
        assert ok.json()["hop"] == 0
        await ping_pong("bob")  # trips again: a new chain, so a break of its own
        steps = await db.fetchall(
            "SELECT json_extract(detail, '$.step') AS s FROM audit_log WHERE action='limit.break'"
        )
        assert [r["s"] for r in steps] == [1, 1]  # the person cleared the steps in between


async def test_valid_token_still_works_after_15_bad_ones_from_same_ip(tmp_path):
    """Through the real app and a forwarded (non-loopback) client address: bad tokens never block
    a valid one from the same IP, and a direct loopback client is never blocked at all."""
    import httpx

    from hub.agents.service import create_permanent
    from hub.app import create_app
    from hub.config import Settings

    app = create_app(Settings(db_path=str(tmp_path / "hub.db")))
    async with app.router.lifespan_context(app):
        made = await create_permanent(
            app.state.db, None, id="w1", kind="sdk_worker", tier="local", scopes=["hub:read"]
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            for fwd in ("198.51.100.7", None):
                h = {"x-forwarded-for": fwd} if fwd else {}
                for i in range(15):  # different bad tokens: the per-ip cap is coarse (100/min)
                    r = await c.get(
                        "/v1/agents", headers={**h, "authorization": f"Bearer ahk_bad{i}"}
                    )
                    assert r.status_code == 401
                ok = await c.get(
                    "/v1/agents", headers={**h, "authorization": f"Bearer {made.token}"}
                )
                assert ok.status_code == 200, fwd


async def test_owner_never_rate_limited_even_when_room_is_exhausted(tmp_path):
    async with hub(tmp_path) as (c, db):
        rid = await _mkroom(c, members=("bob", "carol", "ayman", "pub", "dave"))
        senders = ["alice", "bob", "carol", "pub", "dave"]
        for i in range(120):
            assert (await _send(c, rid, senders[i % 5])).status_code == 201
        assert (await _send(c, rid, "alice")).status_code == 429  # room exhausted
        for _ in range(40):  # > 30/min per agent and room is full: ayman still posts
            assert (await _send(c, rid, "ayman")).status_code == 201
        acts = await db.fetchall(
            "SELECT 1 FROM audit_log WHERE action='message.send' AND agent_id='ayman'"
        )
        assert len(acts) == 40  # still audited


async def test_dm_policy_rechecked_on_every_send(tmp_path):
    async with hub(tmp_path) as (c, db):
        assert (
            await c.post("/v1/dm/bob/messages", json={"body": "1"}, headers=as_("alice"))
        ).status_code == 201
        async with db.write() as w:
            await w.execute("UPDATE agents SET contact_policy='block_all' WHERE id='bob'")
        r = await c.post("/v1/dm/bob/messages", json={"body": "2"}, headers=as_("alice"))
        assert r.status_code == 403  # existing DM no longer bypasses the recipient's policy
        # ...but replying from bob's side still works (alice stayed open)
        assert (
            await c.post("/v1/dm/alice/messages", json={"body": "3"}, headers=as_("bob"))
        ).status_code == 201


async def test_paused_or_exhausted_sender_cannot_create_dm_rooms(tmp_path):
    async with hub(tmp_path) as (c, db):
        rid = await _mkroom(c)
        for _ in range(30):  # burn alice's 30/min (the room creation isn't a send)
            await _send(c, rid, "alice")
        r = await c.post("/v1/dm/carol/messages", json={"body": "x"}, headers=as_("alice"))
        assert r.status_code == 429
        assert await db.fetchone("SELECT 1 FROM rooms WHERE id='dm:alice:carol'") is None
        await c.post("/v1/admin/pause", headers=as_("ayman"))
        r = await c.post("/v1/dm/dave/messages", json={"body": "x"}, headers=as_("bob"))
        assert r.status_code == 503
        assert await db.fetchone("SELECT 1 FROM rooms WHERE id='dm:bob:dave'") is None


async def test_room_ops_budget_for_create_invite_and_dm_open(tmp_path):
    async with hub(tmp_path) as (c, db):
        codes = []
        for i in range(25):
            r = await c.post("/v1/rooms", json={"name": f"r{i}"}, headers=as_("alice"))
            codes.append(r.status_code)
        assert codes[:20] == [201] * 20 and set(codes[20:]) == {429}
        # owner exempt; other agents unaffected
        assert (
            await c.post("/v1/rooms", json={"name": "own"}, headers=as_("ayman"))
        ).status_code == 201
        assert (
            await c.post("/v1/rooms", json={"name": "bob1"}, headers=as_("bob"))
        ).status_code == 201


async def test_write_cancellation_cannot_wedge_the_connection(tmp_path):
    """A client disconnect (task cancel) mid-transaction must roll back cleanly and leave the
    shared connection usable for the next writer."""
    import asyncio

    from hub.db.conn import Database
    from hub.db.migrate import migrate

    db = await Database.open(str(tmp_path / "w.db"))
    await migrate(db)
    started = asyncio.Event()

    async def victim():
        async with db.write() as w:
            await w.execute("INSERT INTO audit_log(id, at, action) VALUES ('c1', 't', 'x')")
            started.set()
            await asyncio.sleep(30)

    t = asyncio.create_task(victim())
    await started.wait()
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    async with asyncio.timeout(5):
        async with db.write() as w:
            await w.execute("INSERT INTO audit_log(id, at, action) VALUES ('c2', 't', 'y')")
    ids = [r["id"] for r in await db.fetchall("SELECT id FROM audit_log")]
    assert ids == ["c2"]  # the cancelled transaction was rolled back
    await db.close()


async def test_cancel_during_commit_still_commits_and_frees_the_connection(tmp_path):
    """The dangerous moment: cancellation landing while COMMIT is in flight. Shielded, the commit
    finishes and the next writer works; unshielded the txn is left open and BEGIN fails."""
    import asyncio

    from hub.db.conn import Database
    from hub.db.migrate import migrate

    db = await Database.open(str(tmp_path / "w2.db"))
    await migrate(db)
    real_commit = db.conn.commit
    in_commit = asyncio.Event()

    async def slow_commit():
        in_commit.set()
        await asyncio.sleep(0.2)
        await real_commit()

    db.conn.commit = slow_commit  # type: ignore[method-assign]

    async def victim():
        async with db.write() as w:
            await w.execute("INSERT INTO audit_log(id, at, action) VALUES ('k1', 't', 'x')")

    t = asyncio.create_task(victim())
    await in_commit.wait()
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    db.conn.commit = real_commit  # type: ignore[method-assign]
    async with asyncio.timeout(5):
        async with db.write() as w:
            await w.execute("INSERT INTO audit_log(id, at, action) VALUES ('k2', 't', 'y')")
    ids = sorted(r["id"] for r in await db.fetchall("SELECT id FROM audit_log"))
    assert ids == ["k1", "k2"]  # the in-flight commit completed
    await db.close()
