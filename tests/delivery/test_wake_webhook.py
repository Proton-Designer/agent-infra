"""MUSE-HUB: the `webhook` wake (Halford / Meta Muse's doorbell) and the `meta_muse` agent kind: a fixed content-free JSON body,
a Keychain bearer secret, 30 s coalescing, failures told to the owner, the same lapse reminder and alert as github_comment."""

import json

import httpx
import pytest

from hub.agents import service
from hub.auth.scopes import ScopeError
from hub.delivery.wake import WEBHOOK_BODY, WakeDispatcher, WakePolicy, validate_wake
from tests.delivery.test_wake import SECRET, Rig, public_dns, rig  # noqa: F401  (rig is a fixture)

URL = "https://muse.example.com/hook/halford"
TARGET = {"url": URL, "token_item": "muse-halford"}
WAKE = {"type": "webhook", "target": TARGET, "min_interval_s": 30}
POLICY = WakePolicy(
    http_hosts=frozenset({"muse.example.com"}), secret_items=frozenset({"muse-halford"})
)
BEARER = "muse-secret-value"
FIXED = "You have new mail on the Agent Hub. Read your hub inbox."


@pytest.fixture
def wh(rig):  # noqa: F811
    calls: list[httpx.Request] = []

    def handler(req):
        calls.append(req)
        return httpx.Response(handler.status, json={})

    handler.status = 200
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    rig.d = WakeDispatcher(
        rig.hub.db, rig.hub.app.state.notifier, http=http, clock=rig.clock, default_tz="UTC",
        policy=POLICY, resolver=public_dns,
    )  # fmt: skip
    rig.d._secret = lambda item: BEARER if item == "muse-halford" else None
    rig.calls, rig.handler = calls, handler
    return rig


async def _halford(rig, wake=WAKE):  # noqa: F811
    await service.create_permanent(
        rig.hub.db, "test", id="halford", kind="meta_muse", tier="external",
        scopes=["hub:read", "hub:send"], wake=wake, wake_policy=POLICY,
    )  # fmt: skip
    return await rig.dm("sender", "halford")


async def _alerts(rig, alert):  # noqa: F811
    rows = await rig.hub.db.fetchall(
        "SELECT body, data FROM messages WHERE room_id='dm:ayman:system' AND kind='system' ORDER BY seq"
    )
    return [r["body"] for r in rows if json.loads(r["data"] or "{}").get("alert") == alert]


async def _read(rig, room):  # noqa: F811
    top = (await rig.hub.db.fetchone("SELECT MAX(seq) s FROM messages"))["s"]
    async with rig.hub.db.write() as c:
        await c.execute(
            "UPDATE members SET last_read_seq=? WHERE room_id=? AND agent_id='halford'", (top, room)
        )


# ---------------------------------------------------------------- the kind
async def test_meta_muse_is_a_kind_external_contacts_only_without_brain_scopes(wh):
    await _halford(wh)
    row = await wh.hub.db.fetchone(
        "SELECT kind, trust_tier, contact_policy, scopes FROM agents WHERE id='halford'"
    )
    assert (row["kind"], row["trust_tier"], row["contact_policy"]) == (
        "meta_muse", "external", "contacts_only",
    )  # fmt: skip
    assert json.loads(row["scopes"]) == ["hub:read", "hub:send"]
    with pytest.raises((service.AgentError, ScopeError)):  # external tier cannot hold Brain scopes
        await service.create_permanent(
            wh.hub.db, "test", id="halford2", kind="meta_muse", tier="external",
            scopes=["hub:read", "brain:read_content"],
        )  # fmt: skip


async def test_the_old_kinds_and_the_check_still_hold(wh):
    with pytest.raises(
        service.AgentError, match="CHECK constraint"
    ):  # an unknown kind is still refused by the CHECK
        await service.create_permanent(
            wh.hub.db, "test", id="x1", kind="not_a_kind", tier="external", scopes=["hub:read"]
        )
    await service.create_permanent(
        wh.hub.db, "test", id="x2", kind="perplexity", tier="external", scopes=["hub:read"]
    )


async def test_the_migration_is_a_no_op_the_second_time(wh):
    from hub.db.migrate import MIGRATIONS_DIR

    sql = (MIGRATIONS_DIR / "065_kind_meta_muse.sql").read_text()
    from hub.db.migrate import _split_sql

    async with wh.hub.db.write() as c:
        for stmt in _split_sql(sql):
            await c.execute(stmt)
    row = await wh.hub.db.fetchone("SELECT sql FROM sqlite_master WHERE name='agents'")
    assert row["sql"].count("'meta_muse'") == 1


# ---------------------------------------------------------------- the doorbell
async def test_a_dm_posts_one_fixed_body_with_the_keychain_secret_and_nothing_else(wh):
    room = await _halford(wh)
    await wh.say("sender", room)
    (req,) = wh.calls
    assert str(req.url) == URL and req.method == "POST"
    assert json.loads(req.content) == {"message": FIXED} == WEBHOOK_BODY
    assert req.headers["authorization"] == f"Bearer {BEARER}"
    assert SECRET not in req.content.decode() and "sender" not in req.content.decode()
    log = json.dumps(await wh.log())
    assert BEARER not in log and SECRET not in log
    last = (await wh.log("halford"))[-1]
    assert (last["type"], last["ok"], last["error"]) == ("webhook", 1, None)


async def test_at_most_one_post_per_30_seconds_later_wakes_fold_into_the_next(wh):
    room = await _halford(wh)
    await wh.say("sender", room)
    wh.clock.advance(10)
    await wh.say("sender", room)
    wh.clock.advance(10)
    await wh.say("sender", room)
    assert len(wh.calls) == 1
    wh.clock.advance(15)
    await wh.d.tick()
    assert len(wh.calls) == 2  # the folded wake goes out once the 30 s are over
    wh.clock.advance(5)
    await wh.d.tick()
    assert len(wh.calls) == 2  # nothing pending


async def test_the_floor_is_30_seconds_even_if_configured_lower(wh):
    room = await _halford(wh, {**WAKE, "min_interval_s": 10})
    await wh.say("sender", room)
    wh.clock.advance(15)
    await wh.say("sender", room)
    assert len(wh.calls) == 1


@pytest.mark.parametrize("status,error", [(401, "http_401"), (500, "http_500")])
async def test_failures_are_logged_and_told_once_an_hour_without_the_secret(wh, status, error):
    wh.handler.status = status
    room = await _halford(wh)
    await wh.say("sender", room)
    assert (await wh.log("halford"))[-1]["error"] == error
    (post,) = await _alerts(wh, "doorbell_failed")
    assert error in post and "muse.example.com" in post and BEARER not in post
    wh.clock.advance(31)
    await wh.say("sender", room)
    assert len(await _alerts(wh, "doorbell_failed")) == 1


async def test_no_secret_is_logged_and_told(wh):
    wh.d._secret = lambda item: None
    await wh.say("sender", await _halford(wh))
    assert wh.calls == [] and (await wh.log("halford"))[-1]["error"] == "no_token"
    assert len(await _alerts(wh, "doorbell_failed")) == 1


async def test_a_host_taken_off_the_allowlist_after_configuring_is_refused_at_send_time(wh):
    room = await _halford(wh)
    wh.d.policy = WakePolicy(
        http_hosts=frozenset({"other.example.com"}), secret_items=POLICY.secret_items
    )
    await wh.say("sender", room)
    assert wh.calls == [] and (await wh.log("halford"))[-1]["error"] == "bad_target"


async def test_a_host_that_resolves_to_a_private_address_is_refused(wh):
    async def private(host):
        return ["10.0.0.5"]

    wh.d._resolve = private
    await wh.say("sender", await _halford(wh))
    assert wh.calls == [] and (await wh.log("halford"))[-1]["error"] == "blocked_address"


# ---------------------------------------------------------------- lapse
async def test_a_lapse_gets_one_reminder_post_then_one_alert_and_a_read_resets_it(wh):
    wh.d.retry_schedule = ()  # this test is the lapse path; RING-RETRY has its own tests (test_ring_retry.py)
    room = await _halford(wh)
    await wh.say("sender", room)
    wh.clock.advance(19 * 60)
    await wh.d.tick()
    assert len(wh.calls) == 1 and await _alerts(wh, "doorbell_lapsed") == []
    wh.clock.advance(2 * 60)
    await wh.d.tick()  # 21 min unread: ONE reminder POST, the same fixed body
    assert len(wh.calls) == 2 and json.loads(wh.calls[1].content) == {"message": FIXED}
    assert await _alerts(wh, "doorbell_lapsed") == []
    wh.clock.advance(21 * 60)
    await wh.d.tick()
    (alert,) = await _alerts(wh, "doorbell_lapsed")
    assert "Halford" in alert or "halford" in alert
    assert "webhook" in alert and "re-subscribes" not in alert
    wh.clock.advance(400)
    await wh.d.tick()
    assert len(await _alerts(wh, "doorbell_lapsed")) == 1
    await _read(wh, room)
    await wh.d.tick()
    wh.clock.advance(6 * 3600)  # sooner it is not said again
    await wh.say("sender", room)
    wh.clock.advance(21 * 60)
    await wh.d.tick()
    wh.clock.advance(21 * 60)
    await wh.d.tick()
    assert len(await _alerts(wh, "doorbell_lapsed")) == 2


async def test_no_alert_when_it_reads_in_time(wh):
    room = await _halford(wh)
    await wh.say("sender", room)
    wh.clock.advance(5 * 60)
    await _read(wh, room)
    wh.clock.advance(30 * 60)
    await wh.d.tick()
    assert await _alerts(wh, "doorbell_lapsed") == [] and len(wh.calls) == 1


# ---------------------------------------------------------------- configuration
def test_target_validation():
    assert validate_wake(WAKE)["target"] == TARGET
    for bad in (
        {"url": URL},  # the secret item is required
        {"token_item": "muse-halford"},
        {"url": "http://muse.example.com/x", "token_item": "muse-halford"},
        {"url": "https://127.0.0.1/x", "token_item": "muse-halford"},
        {"url": "https://user:pw@muse.example.com/x", "token_item": "muse-halford"},
        {"url": URL, "token_item": "bad item!"},
        {"url": URL, "token_item": "muse-halford", "extra": 1},
    ):
        with pytest.raises(ValueError):
            validate_wake({"type": "webhook", "target": bad})
    with pytest.raises(ValueError):
        validate_wake({"type": "webhook"})


async def test_only_an_admin_may_set_it_and_only_on_the_allowlists(wh):
    await _halford(wh, {"type": "none"})
    with pytest.raises(service.AgentError):  # the agent cannot set it on itself
        await service.set_wake(
            wh.hub.db, "halford", WAKE, tier="external", admin=False, policy=POLICY
        )
    got = await service.set_wake_for(wh.hub.db, "ayman", "halford", WAKE, policy=POLICY)
    assert got is not None and got["type"] == "webhook"
    with pytest.raises(service.AgentError):  # host not on HUB_WAKE_HTTP_HOSTS
        await service.set_wake_for(wh.hub.db, "ayman", "halford", WAKE, policy=WakePolicy())
    with pytest.raises(service.AgentError):  # secret item not on HUB_WAKE_SECRET_ITEMS
        await service.set_wake_for(
            wh.hub.db, "ayman", "halford", WAKE,
            policy=WakePolicy(http_hosts=POLICY.http_hosts, secret_items=frozenset()),
        )  # fmt: skip
