"""The caps and the "once" of a ring, with two callers at the same moment (tests/at_once.py)."""

import asyncio
import json

import httpx

from hub.delivery import wake as wakes
from hub.delivery.email_ring import DEFAULT_DAILY_CAP
from hub.delivery.wake import CODEX_AUTH_REJECTED, MAX_PER_HOUR, WAKE_PENDING, WakeDispatcher, _Ring
from tests.at_once import at_once
from tests.delivery.conftest import add_message
from tests.delivery.test_wake import NTFY, public_dns, rig  # noqa: F401
from tests.delivery.test_wake_email import _agent, em  # noqa: F401


async def rang(rig, agent, n, wtype="ntfy", ago_s=60):  # noqa: F811
    """`n` rings that went out before."""
    at = (rig.clock.t - wakes.timedelta(seconds=ago_s)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    async with rig.hub.db.write() as c:
        await c.executemany(
            "INSERT INTO wake_log(id, agent_id, type, reason, at, ok) VALUES (?,?,?,'x',?,1)",
            [(f"{wtype}{i}", agent, wtype, at) for i in range(n)],
        )


def second(rig, **kw):  # noqa: F811
    """Another dispatcher on the same database: nothing in memory is shared, only what is stored can keep them apart."""
    return WakeDispatcher(
        rig.hub.db, rig.hub.app.state.notifier, http=rig.d._http, clock=rig.clock, default_tz="UTC",
        policy=rig.d.policy, resolver=public_dns, **kw,
    )  # fmt: skip


async def test_the_last_place_under_the_hourly_cap_goes_to_one_of_two(rig):  # noqa: F811
    await rig.agent("bob")
    room = await rig.dm("sender", "bob")
    await rang(rig, "bob", MAX_PER_HOUR - 1)
    _, seq = await add_message(rig.hub, "sender", room=room)
    await at_once(rig.hub.db, rig.d.on_message(seq), second(rig).on_message(seq))
    assert len(rig.posts) == 1
    rows = await rig.log("bob")
    assert sum(r["type"] != wakes.SUPPRESSED for r in rows) == MAX_PER_HOUR
    assert [r["error"] for r in rows if r["type"] == wakes.SUPPRESSED] == ["cap_reached"]
    held = await rig.hub.db.fetchone("SELECT due FROM wake_held WHERE agent_id='bob'")
    assert held is not None  # the other one is not lost: it goes when the window moves on


async def test_the_last_mail_of_the_day_goes_to_one_of_two_and_no_number_is_used_twice(em):  # noqa: F811
    room = await _agent(em)
    await rang(em, "alfred", DEFAULT_DAILY_CAP - 1, "email", ago_s=5 * 3600)
    _, seq = await add_message(em.hub, "sender", room=room)
    other = second(em, mailer=em.mail)
    other._secret = em.d._secret
    await at_once(em.hub.db, em.d.on_message(seq), other.on_message(seq))
    assert [n for _, n in em.mail.when] == [DEFAULT_DAILY_CAP]
    assert [r["error"] for r in await em.log("alfred") if not r["ok"]] == ["daily_cap"]


async def test_two_mails_at_once_have_two_numbers(em):  # noqa: F811
    room = await _agent(em)
    _, seq = await add_message(em.hub, "sender", room=room)
    other = second(em, mailer=em.mail)
    other._secret = em.d._secret
    await at_once(em.hub.db, em.d.on_message(seq), other.on_message(seq))
    assert sorted(n for _, n in em.mail.when) == [1, 2]


async def test_a_retry_and_a_new_ring_do_not_share_the_last_place(rig):  # noqa: F811
    hook = {
        "type": "webhook",
        "target": {"url": "https://api.example.com/hook", "token_item": "routine-tok"},
    }
    await rig.agent("bob", hook)
    rig.d._secret = lambda item: "s"
    room = await rig.dm("sender", "bob")
    _, seq = await add_message(rig.hub, "sender", room=room)
    await rang(rig, "bob", MAX_PER_HOUR - 1)
    ring = _Ring(rig.clock.t.timestamp() - 300, {room: seq}, seqs=[seq])
    got = await at_once(rig.hub.db, rig.d._retry("bob", ring), rig.d.on_message(seq))
    assert got[0] in (True, False) and len(rig.posts) == 1
    assert ring.retries == int(got[0])


async def test_one_waiting_wake_judged_twice_at_once_rings_once(rig):  # noqa: F811
    """The clock and a request (a wake was just registered) look at the same waiting wake."""
    await rig.agent("bob")
    room = await rig.dm("sender", "bob")
    _, seq = await add_message(rig.hub, "sender", room=room)
    st = wakes._Pending()
    rig.d._count(st, "", "sender", room, seq)
    rig.d._pending["bob"] = st
    await asyncio.gather(rig.d._fire_due("bob"), rig.d._fire_due("bob"), rig.d._fire_due("bob"))
    assert len(rig.posts) == 1 and len(await rig.log("bob")) == 1


async def test_a_message_that_comes_while_a_ring_is_judged_keeps_the_distance(rig):  # noqa: F811
    await rig.agent("bob")
    room = await rig.dm("sender", "bob")
    seqs = [(await add_message(rig.hub, "sender", room=room))[1] for _ in range(3)]
    await at_once(rig.hub.db, *(rig.d.on_message(s) for s in seqs))
    assert len(rig.posts) == 1
    rig.clock.advance(61)
    await rig.d.tick()
    assert len(rig.posts) <= 2  # what the first did not carry comes in one, a minute later


async def test_a_ring_is_on_record_before_it_leaves_the_hub(rig):  # noqa: F811
    """So whoever asks meanwhile counts it, and a hub that stops here does not start a second session for the same mail."""
    seen = []

    async def handler(_req):
        rows = await rig.hub.db.fetchall("SELECT ok, error FROM wake_log WHERE agent_id='bob'")
        seen.extend(tuple(r) for r in rows)
        return httpx.Response(200)

    rig.d._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    hook = {
        "type": "webhook",
        "target": {"url": "https://api.example.com/hook", "token_item": "routine-tok"},
    }
    await rig.agent("bob", hook)
    rig.d._secret = lambda item: "s"
    await rig.say("sender", await rig.dm("sender", "bob"))
    assert seen == [(0, WAKE_PENDING)]
    (row,) = await rig.log("bob")
    assert (row["ok"], row["error"]) == (1, None)


async def test_two_refusals_at_once_are_told_once_and_not_never(rig):  # noqa: F811
    """Each used to see the other's row and leave the telling to it."""
    await rig.agent("bob")
    await rang(rig, "bob", 2, "codex")
    async with rig.hub.db.write() as c:
        await c.execute("UPDATE wake_log SET ok=0, error=?", (WAKE_PENDING,))
    st = wakes._Pending()
    waiting = [wakes._Await("bob", "node-mini", 0.0, st, "codex") for _ in range(2)]
    await at_once(
        rig.hub.db,
        *(
            rig.d._finish(f"codex{i}", w, ok=False, error=CODEX_AUTH_REJECTED)
            for i, w in enumerate(waiting)
        ),
    )
    rows = await rig.hub.db.fetchall("SELECT data FROM messages WHERE room_id='dm:ayman:system'")
    assert [json.loads(r["data"])["alert"] for r in rows] == ["codex_auth"]


async def test_rings_kept_from_before_a_restart_survive_two_first_rings_at_once(rig):  # noqa: F811
    kept = {"rings": {"old": {"at": 1.0, "marks": {"r": 1}}}, "lapsed": {}}
    async with rig.hub.db.write() as c:
        await c.execute(
            "INSERT INTO hub_state(key, value, updated_at) VALUES ('wake_rings', ?, 'x')",
            (json.dumps(kept),),
        )
    await asyncio.gather(rig.d._note_ring("a", None), rig.d._note_ring("b", None))
    row = await rig.hub.db.fetchone("SELECT value FROM hub_state WHERE key='wake_rings'")
    assert set(json.loads(row["value"])["rings"]) == {"old", "a", "b"}


async def test_a_room_ring_opens_one_window(rig, monkeypatch):  # noqa: F811
    await rig.agent("bob", {**NTFY, "min_interval_s": 60})
    await rang(rig, "bob", 3)  # the ring of each went out: rows ntfy0 to ntfy2
    opened = []
    monkeypatch.setattr(wakes, "utc_now", lambda: opened.append(1) or "x")
    await at_once(rig.hub.db, *(rig.d._open_window("bob", f"ntfy{i}") for i in range(3)))
    assert len(opened) == 1  # an open window is not opened again by the next ring
