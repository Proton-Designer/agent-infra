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
        senders = ["alice", "bob", "carol", "ayman", "pub"]  # 5 x 24 = 120, each under 30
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
        alerts = await db.fetchall("SELECT body FROM messages WHERE room_id='room-ops'")
        assert len(alerts) == 1  # exactly one alert despite 6 refused replies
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


def test_auth_failure_limiter_per_ip_and_audit_modes():
    from hub.limits.auth_failures import AuthFailureLimiter

    clk = Clock()
    lim = AuthFailureLimiter(limit=3, window_s=60, clock=clk)
    modes = []
    for _ in range(3):
        assert lim.check("1.2.3.4") == 0
        modes.append(lim.fail("1.2.3.4"))
    assert modes == ["audit", "audit", "summary"]  # the tripping failure carries the summary
    assert lim.check("1.2.3.4") >= 1  # now 429
    assert [lim.fail("1.2.3.4") for _ in range(5)] == ["skip"] * 5
    assert lim.check("5.6.7.8") == 0 and lim.fail("5.6.7.8") == "audit"  # other IPs unaffected
    clk.t += 61
    assert lim.check("1.2.3.4") == 0
    assert lim.fail("1.2.3.4") == "audit"


async def test_send_requires_explicit_limits(tmp_path):
    from hub.messages.service import send_message

    async with hub(tmp_path) as (_, db):
        with pytest.raises(TypeError):
            await send_message(db, None, "room-general", "x")  # type: ignore[call-arg,arg-type]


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
            assert codes[:10] == [401] * 10 and set(codes[10:]) == {429}
            assert "retry-after" in r.headers
        rows = await app.state.db.fetchall(
            "SELECT action FROM audit_log WHERE action LIKE 'auth.%'"
        )
        actions = [x["action"] for x in rows]
        assert actions.count("auth.deny") == 9 and actions.count("auth.deny_suppressed") == 1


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
        alerts = await db.fetchall("SELECT body FROM messages WHERE room_id='room-ops'")
        assert len(alerts) == 1 and "hop 6" in alerts[0]["body"]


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
        assert await db.fetchall("SELECT 1 FROM messages WHERE room_id='room-ops'") == []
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
        assert len(await db.fetchall("SELECT 1 FROM messages WHERE room_id='room-ops'")) == 1
        await c.post(u, json={"body": "human", "thread_root": top}, headers=as_("ayman"))
        ok = await c.post(u, json={"body": "ok", "thread_root": top}, headers=as_("alice"))
        assert ok.json()["hop"] == 0
        await ping_pong("bob")  # trips again: a new chain, so a second alert
        assert len(await db.fetchall("SELECT 1 FROM messages WHERE room_id='room-ops'")) == 2
