# ruff: noqa
"""Item 10. Each test states what SHOULD hold (one real-world event = one push); a failure is a reproduction."""
from datetime import UTC, datetime, timedelta
import json
import pytest
from hub.delivery import unread
from hub.machines import service as machines, vitals
from hub.messages import attention, system_posts
from hub.teams import ask_owner, permission_asks, pipeline
from tests.delivery.conftest import add_message, hub  # noqa
from tests.messages.test_attention import NIGHT, NOON, item, states
from tests.teams.test_truth import E1, card, repo, setup  # noqa
from tests.messages.test_attention import on  # noqa

pytestmark = pytest.mark.asyncio


@pytest.fixture
def att(hub, monkeypatch):
    attention.configure(True, 8, "00:00-00:00", "America/Chicago", per_source=8)  # no quiet hours, roomy shares: dedupe alone decides
    monkeypatch.setattr(ask_owner, "ON", True)
    yield hub
    attention.configure(False, 8, "23:00-07:00", "America/Chicago")


async def drain(h, now=None):
    """Exactly what the wake dispatcher asks for each stored message, in order (class from its own code for an unclassed one)."""
    d = h.app.state.wake
    now = now or datetime.now(UTC)
    d._clock = lambda: now
    for r in await h.db.fetchall(
        "SELECT m.*, r.kind AS rkind, r.id AS rid FROM messages m JOIN rooms r ON r.id=m.room_id"
        " LEFT JOIN attention_items a ON a.seq=m.seq WHERE (a.seq IS NULL OR a.state='new') AND (m.kind='task_update' OR a.seq IS NOT NULL) ORDER BY m.seq"
    ):
        await d._owner_may(r["seq"], r)
    return [r["subject_key"] for r in await h.db.fetchall("SELECT subject_key FROM attention_items WHERE state='pushed' ORDER BY seq")]


def short(keys):
    return [k.split(":")[0] for k in keys]


async def test_control_block_task_alone_pushes_once(att, repo):
    team = await setup(att, repo)
    t = await card(att, team, "x", "in_progress")
    await drain(att)
    r = await team.call("e1", "POST", f"/v1/tasks/{t}/block", json={"on_kind": "owner", "on_id": "ayman", "reason": "need a key"})
    assert r.status_code < 300, r.text
    got = await drain(att)
    assert len(got) == 1, got


async def test_one_need_told_by_block_and_by_ask_owner(att, repo):
    """The lead's rules offer both: block the card on Ayman, and ask him the question the card waits on."""
    team = await setup(att, repo)
    t = await card(att, team, "x", "in_progress")
    r = await team.call("e1", "POST", f"/v1/tasks/{t}/block", json={"on_kind": "owner", "on_id": "ayman", "reason": "which db?"})
    assert r.status_code < 300, r.text
    ctx = type("C", (), {"agent_id": E1, "tier": "local", "scopes": frozenset({"hub:send", "hub:tasks"}), "kind": "claude_code"})()
    await ask_owner.create(att.db, att.app.state, ctx, "which db?", ["pg", "sqlite"], "pg", 60)
    got = await drain(att)
    assert len(got) == 1, got


async def test_one_card_waiting_on_him_told_by_two_agents(att, repo):
    """input:<agent>:<task> carries the agent: when the card changes hands inside the hour it is a second push."""
    team = await setup(att, repo)
    t = await card(att, team, "x", "in_progress")
    d = {"task": t, "state": "input_required"}
    for who in (E1, "kg2-lead-1"):
        async with att.db.write() as c:
            await c.execute("INSERT INTO messages(id, room_id, sender_id, kind, body, data, created_at) SELECT ?, room_id, ?, 'task_update','task input_required',?,? FROM messages WHERE id=?",
                            (f"u-{who}", who, json.dumps(d), attention._iso(datetime.now(UTC)), t))
    got = await drain(att)
    assert len(got) == 1, got


async def test_one_permission_prompt_told_as_question_and_as_wait(att, monkeypatch):
    """PermissionRequest hook asks him (ask:<id>); unanswered, the terminal prompt appears and 2 min later it is told again."""
    await att.make("eng1", scopes=["hub:read", "hub:send"])
    ctx = type("C", (), {"agent_id": "eng1", "tier": "local", "scopes": frozenset({"hub:send"}), "kind": "claude_code"})()
    await ask_owner.create(att.db, att.app.state, ctx, "eng1 wants to run Bash: make deploy", ["Allow once", "Deny"], "Deny", 5, reply=permission_asks.HOOK_REPLY)
    now = datetime.now(UTC)
    since = attention._iso(now - timedelta(minutes=3))
    async with att.db.write() as c:
        await c.execute("INSERT INTO agent_beacons(agent_id, state, at, since) VALUES ('eng1','blocked_permission',?,?)", (since, since))
    await attention.collect(att.db, None, now)
    got = await drain(att)
    assert len(got) == 1, got



async def test_one_deaf_agent_told_once_per_sender(att, monkeypatch):
    """stuck:<agent>:<sender>:<since>: three people wrote to one dead session = three pushes, then nothing links them."""
    from hub.delivery import ladder
    now = datetime.now(UTC)
    for a in ("deaf", "s1", "s2", "s3"):
        await att.make(a, scopes=["hub:read", "hub:send"])

    async def stuck(db, at=None):
        return [{"agent_id": "deaf", "sender_id": s, "n": 1, "since": attention._iso(now), "top": i, "reason": None} for i, s in enumerate(("s1", "s2", "s3"))]
    monkeypatch.setattr(ladder, "stuck", stuck)
    await attention.collect(att.db, None, now)
    got = await drain(att)
    assert len(got) == 1, got


async def test_one_sleeping_machine_told_as_machine_and_once_per_agent_on_it(att):
    """The MacBook sleeps: `machine:macbook`, and 15 min of unread for each agent that lives there."""
    now = datetime.now(UTC)
    await att.make("mb1", scopes=["hub:read", "hub:send"]); await att.make("mb2", scopes=["hub:read", "hub:send"]); await att.make("peer", scopes=["hub:read", "hub:send"])
    async with att.db.write() as c:
        await c.execute("UPDATE agents SET machine='macbook' WHERE id IN ('mb1','mb2')")
        await c.execute("INSERT INTO machines(host, last_report_at, metrics) VALUES ('macbook', ?, '{}')", (attention._iso(now - timedelta(minutes=61)),))
    for a in ("mb1", "mb2"):
        async with att.db.write() as c:
            room = await system_posts._ensure_dm(c, "peer", a)
        await add_message(att, "peer", room=room, body="x")
    async with att.db.write() as c:
        await c.execute("UPDATE messages SET created_at=?", (attention._iso(now - timedelta(minutes=20)),))
    await unread.sweep(att.db, None, unread.Config(alarm="on"), now)
    vitals._started = now - timedelta(hours=9)
    await vitals.sweep(att.db, att.app.state, now)
    got = await drain(att, now)
    assert len(got) == 1, got


async def test_an_event_that_lasts_is_pushed_again_every_hour_all_night(att):
    """Overload repeats every 3600 s and the dedupe window is 3600 s: each repeat passes, at night too, outside the budget."""
    attention.configure(True, 8, "23:00-07:00", "America/Chicago")
    n = 0
    for h in range(6):  # 00:00 .. 05:00 in Chicago
        at = NIGHT.replace(hour=6) + timedelta(hours=h, seconds=30 * h)
        async with att.db.write() as c:
            seq = await system_posts.dispatch_owner(c, "Mini is overloaded.", {"alert": "machine_overload"}, cls=attention.INTERRUPT,
                                                    subject="overload:mini", source=attention.HUB, at=attention._iso(at))
        n += await attention.judge(att.db, seq, at)
    assert machines.ALERT_REPEAT_S == 3600.0 and n == 1, f"{n} pushes between midnight and 05:00 for one overload"


async def test_a_laptop_asleep_at_night_does_not_ring(att):
    attention.configure(True, 8, "23:00-07:00", "America/Chicago")
    await vitals._tell(att.db, None, "macbook", "machine_silent", "MacBook has sent no health report for 61 minutes.")
    async with att.db.write() as c:
        await c.execute("UPDATE attention_items SET created_at=?", (attention._iso(NIGHT),))
    got = []
    for r in await att.db.fetchall("SELECT seq, subject_key FROM attention_items WHERE state='new'"):
        if await attention.judge(att.db, r["seq"], NIGHT):
            got.append(r["subject_key"])
    assert got == [], f"rang at 02:00: {got}"


async def test_a_need_that_ended_overnight_is_not_pushed_at_seven(att):
    attention.configure(True, 8, "23:00-07:00", "America/Chicago")
    assert not await item(att, attention.INTERRUPT, "needs-you:T1", NIGHT)  # queued at 02:00
    # the card was unblocked at 02:10: nothing in attention knows, release() asks nobody
    assert not await attention.release(att.db, NIGHT.replace(hour=13, minute=1)), "still pushed at 07:01"


async def test_a_harmless_identity_note_in_ops_does_not_interrupt(att):
    """slack_peer_changed: his own notice is REPORT, but the #ops twin is not in SHARED_QUIET, so the twin interrupts, as @hub."""
    async with att.db.write() as c:
        await system_posts.insert_shared(c, "slack_peer_changed")
    row = await att.db.fetchone("SELECT cls, source FROM attention_items ORDER BY seq DESC LIMIT 1")
    assert (row["cls"], row["source"]) != (attention.INTERRUPT, attention.HUB)


async def test_redteam_fail_line_does_not_push(att):
    """Control: the daily selftest line is an agent's own words in #ops, so it is REPORT and never pushes (attention on)."""
    await att.make("selftest", scopes=["hub:read", "hub:send"])
    _, seq = await add_message(att, "selftest", room="room-ops", body="selftest: FAIL (5/6) redteam-due FAIL")
    row = await att.db.fetchone("SELECT m.*, 'channel' AS rkind, 'room-ops' AS rid FROM messages m WHERE seq=?", (seq,))
    assert not await att.app.state.wake._owner_may(seq, row)


# ---- the other side of the same root: with no notion of an event's start and end, real news is swallowed
async def test_a_second_different_need_on_the_same_card_is_told(att, repo):
    team = await setup(att, repo)
    t = await card(att, team, "x", "in_progress")
    now = datetime.now(UTC)
    for reason, at in (("need the API key", now), ("approve the deploy", now + timedelta(minutes=20))):
        r = await team.call("e1", "POST", f"/v1/tasks/{t}/block", json={"on_kind": "owner", "on_id": "ayman", "reason": reason})
        assert r.status_code < 300, r.text
        got = await drain(att, at)
        r = await team.call("e1", "POST", f"/v1/tasks/{t}/unblock", json={"note": "ok"})
        assert r.status_code < 300, r.text
    assert len(got) == 2, f"pushed {short(got)}; states {await states(att)}"


async def test_a_deaf_agent_whose_doorbell_lapsed_reaches_his_phone(att):
    """`_said_elsewhere` silences the unread alarm because the lapse was told, but the lapse is told as REPORT: nothing pushes."""
    now = datetime.now(UTC)
    for a in ("duet1", "peer"):
        await att.make(a, scopes=["hub:read", "hub:send"])
    async with att.db.write() as c:
        room = await system_posts._ensure_dm(c, "peer", "duet1")
        await c.execute("INSERT INTO hub_state(key, value, updated_at) VALUES ('wake_rings', ?, 't') ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (json.dumps({"rings": {}, "lapsed": {"duet1": {}}}),))
    await att.app.state.wake._owner_alert("duet1's doorbell may have lapsed", "doorbell_lapsed", ("duet1", "lapsed"))
    await add_message(att, "peer", room=room, body="x")
    async with att.db.write() as c:
        await c.execute("UPDATE messages SET created_at=? WHERE sender_id='peer'", (attention._iso(now - timedelta(minutes=30)),))
    await unread.sweep(att.db, None, unread.Config(alarm="on"), now)
    got = await drain(att, now)
    assert len(got) == 1, f"pushed {got}; owner lines {[r['subject_key'] + '=' + r['cls'] for r in await att.db.fetchall('SELECT subject_key, cls FROM attention_items')]}"
