"""No ring is lost: what waits survives a restart, a passing error is tried again, a wait on another room is not listening, and mail
that never led to a ring is found."""
# ruff: noqa: F811  (pytest fixtures imported from the sibling wake test modules)

import asyncio
import logging
from datetime import timedelta
from email.utils import format_datetime

import httpx
import pytest

from hub.agents import service
from hub.delivery import email_ring
from hub.delivery.wake import KINDS, WAKE_TYPES, Sent, WakeDispatcher, WakeKind
from hub.limits.manager import Limits
from hub.messages import attention, system_posts
from tests.delivery.conftest import add_message
from tests.delivery.test_received import mid, post, stamp
from tests.delivery.test_ring_dm_now import ROUTINE, TMUX, tried
from tests.delivery.test_wake import NTFY, SESSION, public_dns, rig, seen  # noqa: F401
from tests.delivery.test_wake_email import _agent, em  # noqa: F401
from tests.delivery.test_wake_github import WAKE as GITHUB
from tests.delivery.test_wake_github import _duet, _ops, gh  # noqa: F401
from tests.delivery.test_wake_webhook import _halford, wh  # noqa: F401


def restart(rig):
    """The hub restarts: nothing in memory survives, the database does."""
    old = rig.d
    rig.d = WakeDispatcher(
        rig.hub.db, old.notifier, http=old._http, clock=rig.clock, default_tz="UTC", policy=old.policy,
        resolver=public_dns, secret_reader=old._secret, gh_token=old._gh_token, mailer=old._mailer,
    )  # fmt: skip


async def pass_time(rig, minutes, step=60):
    for _ in range(int(minutes * 60 / step)):
        rig.clock.advance(step)
        await rig.d.tick()


async def read_all(rig, agent):
    async with rig.hub.db.write() as c:
        await c.execute(
            "UPDATE members SET last_read_seq=(SELECT MAX(seq) FROM messages) WHERE agent_id=?",
            (agent,),
        )


# ------------------------------------------------------------------------------- a restart (any deploy)
@pytest.mark.parametrize("again", [False, True], ids=["no-restart", "restart"])
async def test_a_ring_that_waits_out_the_floor_survives_a_restart(gh, again):
    room = await _duet(gh)
    await gh.say("sender", room)
    await read_all(gh, "duet")
    gh.clock.advance(20)
    await gh.say("sender", room)
    assert len(gh.calls) == 1  # the floor between two comments
    if again:
        restart(gh)
    await pass_time(gh, 10)
    assert len(gh.calls) >= 2


async def test_a_ring_over_the_hourly_cap_survives_a_restart(rig):
    rig.d.max_per_hour = 1
    await rig.agent("bob")
    room = await rig.dm("sender", "bob")
    await rig.say("sender", room)
    rig.clock.advance(61)
    await rig.say("sender", room)
    assert len(rig.posts) == 1
    restart(rig)
    await pass_time(rig, 62)
    assert len(rig.posts) == 2


async def test_a_wake_the_terminal_refused_survives_a_restart(rig):
    node = rig.hub.app.state.notifier.subscribe("node-mini")
    await rig.agent("bob", TMUX, machine="mini")
    await rig.say("sender", await rig.dm("sender", "bob"))
    _, data = node.queue.get_nowait()
    await rig.d.on_result("node-mini", {"id": data["id"], "ok": False, "error": "pane_dialog"})
    restart(rig)
    await pass_time(rig, 1)
    assert node.queue.qsize() == 1


async def test_a_wake_that_was_with_the_machine_when_the_hub_stopped_is_sent_again(rig):
    node = rig.hub.app.state.notifier.subscribe("node-mini")
    await rig.agent("bob", TMUX, machine="mini")
    await post(rig, "dm", decide=True)
    assert (
        node.queue.qsize() == 1
    )  # handed over; its answer finds a new hub, which does not know it
    restart(rig)
    await pass_time(rig, 3)
    assert node.queue.qsize() == 2


@pytest.mark.parametrize("how", ["dm", "mention", "thread"])
async def test_a_message_sent_just_before_a_restart_is_rung_after_it(gh, how):
    """The send is committed, the ring was not decided yet: the new hub never looks at history, except for this."""
    await gh.agent("bob", GITHUB, tier="public")
    await post(gh, how, decide=False)
    restart(gh)
    await gh.d.tick()
    assert gh.calls == []  # an ordinary ring gets its minute
    await pass_time(gh, 2)
    assert len(gh.calls) == 1


# ------------------------------------------------------------------------------- a passing error
def answers(rig, *codes, headers=None):
    """The other side answers these codes in turn, then accepts."""
    left = list(codes)

    def handler(req):
        rig.sent.append(req)
        if not left:
            return httpx.Response(200, json={})
        code = left.pop(0)
        if code == "network":
            raise httpx.ConnectError("down")
        return httpx.Response(code, json={}, headers=headers or {})

    rig.sent = []
    rig.d._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def kind(rig, wake):
    rig.d._secret = lambda item: "tok"
    rig.d._gh_token = lambda: "tok"
    await rig.agent("bob", None, machine="mini")
    await rig.set_wake("bob", wake)
    return await rig.dm("sender", "bob")


WEBHOOK = {
    "type": "webhook",
    "target": {"url": "https://api.example.com/x", "token_item": "routine-tok"},
}
LABEL = {
    **GITHUB,
    "target": {
        **GITHUB["target"],  # type: ignore[dict-item]
        "first_ring_label": {"pr": 1, "label": "ring"},
        "label_mode": "on",
    },
}


@pytest.mark.parametrize("error", ["network", 500, 502, 503, 408, 429])
@pytest.mark.parametrize("wake", [NTFY, WEBHOOK, GITHUB], ids=lambda w: w["type"])
async def test_a_passing_error_is_tried_again_until_it_arrives(rig, wake, error):
    room = await kind(rig, wake)
    rig.d.retry_schedule = ()  # the repeats of a ring that DID go out have their own tests
    answers(rig, error, error)
    await rig.say("sender", room)
    assert len(rig.sent) == 1
    await pass_time(rig, 15)
    assert [r["ok"] for r in await rig.log("bob") if r["type"] == wake["type"]] == [0, 0, 1]


async def test_a_label_ring_whose_comment_fails_too_is_tried_again(rig):
    room = await kind(rig, LABEL)
    rig.d.retry_schedule = ()
    answers(rig, 500, 500)
    await rig.say("sender", room)
    await pass_time(rig, 5)
    assert [r["ok"] for r in await rig.log("bob") if r["type"] == "github_comment"] == [0, 1]


@pytest.mark.parametrize(
    "raised", [TimeoutError("t"), OSError("unreachable")], ids=["timeout", "network"]
)
async def test_a_ring_mail_that_could_not_be_sent_is_tried_again(em, raised):
    em.mail.raises = raised
    em.d.retry_schedule = ()
    await em.say("sender", await _agent(em))
    em.mail.raises = None
    await pass_time(em, 5)
    assert len(em.mail.sent) == 1


async def test_a_ring_mail_held_by_the_global_pause_goes_after_it(em):
    room = await _agent(em)
    em.d.retry_schedule = ()
    await Limits.set_paused(em.hub.db, "ayman", True)
    await em.say("sender", room)
    await pass_time(em, 10)
    assert em.mail.sent == []
    await Limits.set_paused(em.hub.db, "ayman", False)
    await pass_time(em, 31)
    assert len(em.mail.sent) == 1


async def test_a_sleeping_laptop_is_rung_when_it_is_back(rig):
    await rig.agent("bob", TMUX, machine="macbook")
    await rig.say("sender", await rig.dm("sender", "bob"))
    assert await tried(rig, "bob") == [("tmux", "node_offline")]
    await pass_time(rig, 5 * 60, step=300)
    node = rig.hub.app.state.notifier.subscribe("node-macbook")
    await pass_time(rig, 31)
    assert node.queue.qsize() == 1


async def test_it_stops_trying_when_the_mail_is_read(rig):
    room = await kind(rig, NTFY)
    answers(rig, *[503] * 50)
    await rig.say("sender", room)
    await pass_time(rig, 2)
    before = len(rig.sent)
    await read_all(rig, "bob")
    await pass_time(rig, 120, step=300)
    assert len(rig.sent) == before


async def test_a_retry_that_waits_survives_a_restart(rig):
    room = await kind(rig, NTFY)
    answers(rig, 503)
    await rig.say("sender", room)
    http = rig.d._http
    restart(rig)
    rig.d._http = http
    await pass_time(rig, 2)
    assert len(rig.sent) == 2


@pytest.mark.parametrize("form", ["seconds", "date", "github-limit"])
@pytest.mark.parametrize("wake", [NTFY, WEBHOOK, GITHUB], ids=lambda w: w["type"])
async def test_a_server_that_asks_for_patience_gets_it(rig, wake, form):
    room = await kind(rig, wake)
    until = rig.clock() + timedelta(seconds=1200)
    code, headers = {
        "seconds": (429, {"retry-after": "1200"}),
        "date": (429, {"retry-after": format_datetime(until, usegmt=True)}),
        "github-limit": (
            403,
            {"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(int(until.timestamp()))},
        ),
    }[form]
    answers(rig, code, headers=headers)
    await rig.say("sender", room)
    rig.clock.advance(400)
    await rig.say("sender", room)  # a newer message does not cut it short
    await pass_time(rig, 12)
    assert len(rig.sent) == 1
    await pass_time(rig, 3)
    assert len(rig.sent) == 2


@pytest.mark.parametrize("code", [401, 403, 404])
@pytest.mark.parametrize("wake", [NTFY, WEBHOOK, GITHUB, ROUTINE], ids=lambda w: w["type"])
async def test_a_refused_ring_is_not_repeated_and_he_is_told_once(rig, wake, code):
    room = await kind(rig, wake)
    answers(rig, *[code] * 50)
    await rig.say("sender", room)
    await pass_time(rig, 50)
    assert len(rig.sent) == 1
    [line] = await _ops(rig, "doorbell_failed")
    assert f"http_{code}" in line


@pytest.mark.parametrize("error", ["network", 500, 503, 429])
async def test_a_routine_is_never_started_twice_but_he_is_told(rig, error):
    room = await kind(rig, ROUTINE)
    answers(rig, error)
    await rig.say("sender", room)
    await pass_time(rig, 120, step=300)
    assert len(rig.sent) == 1 and len(await _ops(rig, "doorbell_failed")) == 1


async def test_a_long_outage_of_the_other_side_is_one_line_not_one_an_hour(gh):
    gh.handler.status = 503
    await gh.say("sender", await _duet(gh))
    await pass_time(gh, 6 * 60, step=300)
    assert len(gh.calls) > 5 and len(await _ops(gh, "doorbell_failed")) == 1


def test_a_mail_the_server_refuses_for_good_is_not_a_passing_error():
    import smtplib

    assert email_ring.classify(smtplib.SMTPDataError(550, b"no")) not in email_ring.PASSING
    assert email_ring.classify(smtplib.SMTPDataError(451, b"later")) in email_ring.PASSING


# ------------------------------------------------------------------------------- pushes to Ayman
async def owner_alert(rig, source=None):
    async with rig.hub.db.write() as c:
        seq = await system_posts.dispatch_owner(
            c, "x", {"alert": "x"}, cls=attention.INTERRUPT, subject="x", source=source
        )
    await rig.d.on_message(seq)
    return seq


@pytest.mark.parametrize("on", [True, False], ids=["attention-on", "attention-off"])
@pytest.mark.parametrize("error", ["network", 500, 503])
async def test_a_push_to_ayman_that_failed_is_tried_again_and_arrives_once(rig, error, on):
    attention.configure(on, 8, "00:00-00:00", "UTC")
    try:
        await rig.set_wake("ayman", NTFY)
        answers(rig, error)
        await owner_alert(rig)
        assert len(rig.sent) == 1
        await pass_time(rig, 60)
        assert len(rig.sent) == 2
    finally:
        attention.configure(False, 8, "23:00-07:00", "America/Chicago")


async def test_a_line_from_a_room_he_is_not_in_is_tried_again_too(rig):
    await rig.set_wake("ayman", NTFY)
    async with rig.hub.db.write() as c:
        await c.execute("DELETE FROM members WHERE agent_id='ayman' AND room_id='room-ops'")
    answers(rig, 503)
    await rig.say("system", "room-ops", kind="system")
    await pass_time(rig, 2)
    assert len(rig.sent) == 2


@pytest.mark.parametrize("alarm", [False, True], ids=["an-agents", "the-hubs-own"])
async def test_a_retry_that_reaches_his_quiet_hours_waits_for_their_end(rig, alarm):
    """What rings him at night stays what it was: only the hub's own alarms."""
    attention.configure(True, 8, "12:02-13:00", "UTC")
    try:
        await rig.set_wake("ayman", NTFY)
        rig.clock.advance(90)  # 12:01:30
        answers(rig, 503)
        await owner_alert(rig, attention.HUB if alarm else None)
        await pass_time(rig, 50)
        assert len(rig.sent) == (2 if alarm else 1)
        await pass_time(rig, 15)
        assert len(rig.sent) == 2
    finally:
        attention.configure(False, 8, "23:00-07:00", "America/Chicago")


async def test_his_own_refused_push_is_said_in_his_messages_once(rig):
    await rig.set_wake("ayman", NTFY)
    answers(rig, *[401] * 50)
    await owner_alert(rig)
    for r in await rig.hub.db.fetchall("SELECT seq FROM messages WHERE body LIKE 'Pushes to%'"):
        await rig.d.on_message(r["seq"])
    await pass_time(rig, 30)
    assert len(await _ops(rig, "doorbell_failed")) == 1


# ------------------------------------------------------------------------------- listening, to what
@pytest.mark.parametrize("how", ["dm", "mention", "thread"])
async def test_a_wait_on_another_room_is_not_listening_to_this_one(gh, how):
    token = (
        await service.create_permanent(
            gh.hub.db, "test", id="bob", kind="claude_app", tier="public",
            scopes=["hub:read", "hub:send"], wake=GITHUB,
        )
    ).token  # fmt: skip
    waiting = asyncio.create_task(
        gh.hub.client.get("/v1/inbox?wait=1&room=room-ops", headers=gh.hub.h(token))
    )
    while not gh.hub.app.state.notifier.is_listening("bob"):  # noqa: ASYNC110
        await asyncio.sleep(0.01)
    await post(gh, how)
    assert len(gh.calls) == 1
    assert (await waiting).json()["messages"] == []


@pytest.mark.parametrize("by", ["id", "name", "any"])
async def test_a_wait_that_returns_the_message_is_listening(gh, by):
    await gh.agent("bob", GITHUB, tier="public")
    room = {"id": "room-general", "name": "#general", "any": None}[by]
    row = await gh.hub.db.fetchone("SELECT name FROM rooms WHERE id='room-general'")
    waiting = asyncio.create_task(
        gh.d.notifier.wait("bob", 10**9, 5, room=row["name"] if by == "name" else room)
    )
    await asyncio.sleep(0.01)
    await post(gh, "mention")
    waiting.cancel()
    assert gh.calls == []


async def test_a_wait_for_what_is_addressed_to_it_is_not_listening_to_the_room(gh):
    await gh.agent("bob", GITHUB, tier="public")
    await gh.set_notify("room-general", "bob", "all")
    waiting = asyncio.create_task(gh.d.notifier.wait("bob", 10**9, 5, addressed=True))
    await asyncio.sleep(0.01)
    await gh.say("sender", "room-general")
    assert len(gh.calls) == 1  # that wait never returns room chatter
    await post(gh, "dm")
    waiting.cancel()
    assert len(gh.calls) == 1


async def test_a_message_handed_to_a_listener_that_is_gone_is_rung_after_all(gh):
    """A laptop lid closed, a client that hung up: the hub still sees an open stream when the message comes."""
    await gh.agent("bob", GITHUB, tier="public")
    sub = gh.d.notifier.subscribe("bob")
    await post(gh, "dm")
    await pass_time(gh, 5)
    assert gh.calls == []
    gh.d.notifier.unsubscribe(sub)
    await pass_time(gh, 2)
    assert len(gh.calls) == 1


# ------------------------------------------------------------------------------- the sweep
async def test_an_error_while_deciding_is_logged_with_the_message_and_its_ring_still_comes(
    gh, monkeypatch, caplog
):
    from hub.delivery import wake as wake_mod

    await gh.agent("bob", GITHUB, tier="public")

    async def broken(*_a):
        raise RuntimeError("no such luck")

    monkeypatch.setattr(wake_mod.quota, "held", broken)
    _, seq = await post(gh, "dm", decide=False)
    with caplog.at_level(logging.ERROR, logger="hub.wake"):
        await gh.d._decide(seq)
    [line] = [r for r in caplog.records if r.name == "hub.wake"]
    assert (line.seq, line.message_id) == (seq, await mid(gh, seq)) and line.exc_info  # type: ignore[attr-defined]
    monkeypatch.undo()
    await pass_time(gh, 2)
    assert len(gh.calls) == 1


@pytest.mark.parametrize(
    "case", ["rung", "read", "old", "chatter", "cc", "muted", "expired", "no-wake", "paused"]
)
async def test_the_sweep_rings_nobody_for(gh, case):
    await gh.agent("bob", GITHUB if case != "no-wake" else None, tier="public")
    gh.d.retry_schedule = ()
    if case == "chatter":
        await gh.set_notify("room-general", "bob", "all")
        _, seq = await add_message(gh.hub, "sender", room="room-general")
        await stamp(gh, seq)
    else:
        room, seq = await post(gh, "mention" if case == "muted" else "dm", decide=case == "rung")
    async with gh.hub.db.write() as c:
        if case == "read":
            await c.execute("UPDATE members SET last_read_seq=? WHERE agent_id='bob'", (seq,))
        elif case == "cc":
            await c.execute("""UPDATE messages SET cc='["bob"]' WHERE seq=?""", (seq,))
        elif case == "muted":
            await c.execute("UPDATE members SET notify='none' WHERE agent_id='bob'")
        elif case == "expired":
            await c.execute(
                "UPDATE messages SET expires_at='2026-11-22T12:00:30.000Z' WHERE seq=?", (seq,)
            )
    if case == "paused":
        await Limits.set_paused(gh.hub.db, "ayman", True)
    if case == "old":
        gh.clock.advance(25 * 3600)
    before = len(gh.calls)
    await pass_time(gh, 10)
    assert len(gh.calls) == before


async def test_the_sweep_leaves_ayman_to_the_attention_rules(rig):
    await rig.set_wake("ayman", NTFY)
    await post(rig, "dm", to="ayman", decide=False)
    await pass_time(rig, 5)
    assert rig.posts == []


async def test_one_agent_that_cannot_be_handled_does_not_stop_the_others(rig):
    for a in ("aaa", "bob"):
        await rig.agent(a)
        await seen(rig, a)
        await rig.set_notify("room-general", a, "all")
    await rig.say("sender", "room-general")
    real = rig.d._still_wanted

    async def broken(agent_id, st):
        if agent_id == "aaa" and broken.on:
            raise RuntimeError("no such luck")
        return await real(agent_id, st)

    broken.on = True
    rig.d._still_wanted = broken
    rig.clock.advance(80)
    await rig.d.tick()
    assert [r["agent_id"] for r in await rig.log() if r["type"] == "ntfy"] == ["bob"]
    broken.on = False
    await pass_time(rig, 2)  # and it is not lost
    assert {r["agent_id"] for r in await rig.log() if r["type"] == "ntfy"} == {"aaa", "bob"}


# ------------------------------------------------------------------------------- what a wake type is
def test_a_wake_type_cannot_be_added_without_saying_what_it_is():
    assert WAKE_TYPES == tuple(KINDS)
    with pytest.raises(TypeError):
        WakeKind("http")  # type: ignore[call-arg]


@pytest.mark.parametrize("how", ["dm", "mention", "thread"])
@pytest.mark.parametrize("wtype", [t for t, k in KINDS.items() if k.via != "client"])
async def test_what_is_addressed_to_an_agent_rings_at_once_unless_somebody_sits_there(
    rig, wtype, how
):
    """Every type in the table, a new one too: seen a moment ago, then a message for it."""
    await rig.agent("bob", None, machine="mini")
    await rig.set_wake("bob", {"type": wtype, "target": {"session_id": SESSION}})
    await seen(rig, "bob")
    tries = []

    async def send(agent_id, wake, *_a):
        tries.append(wake["type"])
        await rig.d._log(agent_id, wake["type"], "x", ok=True, error=None)
        return Sent(True)

    rig.d._send = send
    await post(rig, how)
    assert tries == ([] if KINDS[wtype].interactive else [wtype])
    rig.clock.advance(80)
    await rig.d.tick()
    assert tries == [wtype]


async def test_a_webhook_agent_seen_a_moment_ago_is_rung_at_once(wh):
    room = await _halford(wh)
    await seen(wh, "halford")
    await wh.say("sender", room)
    assert len(wh.calls) == 1
