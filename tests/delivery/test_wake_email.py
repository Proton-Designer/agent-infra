"""EMAIL-RING: the `email` wake type (Alfred's and Halford's doorbell): one fixed content-free mail from the hub's own account to an
allowlisted address, no real network (a fake mailer stands in for SMTP)."""

import json
import re
import smtplib
from datetime import datetime
from email import message_from_string

import httpx
import pytest

from hub.agents import service
from hub.delivery import email_ring
from hub.delivery.email_ring import EmailPolicy, build
from hub.delivery.wake import WakeDispatcher, WakePolicy, validate_wake
from hub.limits.manager import Limits
from tests.delivery.test_wake import SECRET, Rig, public_dns, rig  # noqa: F401  (rig is a fixture)

SENDER = "hub.ring@gmail.com"
ALFRED_TO = "ayman.main@gmail.com"
HALFORD_TO = "halford@muse.ai"
PASSWORD = "app-pass-word-xyz"
POLICY = WakePolicy(email=EmailPolicy.from_env(SENDER, [ALFRED_TO, HALFORD_TO.upper()], 30))


def wake(name="alfred", to=ALFRED_TO, **kw):
    return {"type": "email", "min_interval_s": 60, "target": {"name": name, "to": to}, **kw}


class Mail:
    def __init__(self):
        self.sent: list[tuple[str, str, str, str]] = []
        self.when: list[tuple[datetime, int]] = []
        self.raises: Exception | None = None

    def __call__(self, sender, to, name, password, at, number):
        if self.raises:
            raise self.raises
        self.sent.append((sender, to, name, password))
        self.when.append((at, number))

    def raw(self, i=-1):
        sender, to, name, _ = self.sent[i]
        at, number = self.when[i]
        return build(sender, to, name, at, number).as_string()


@pytest.fixture
def em(rig):  # noqa: F811
    mail = Mail()
    rig.d = WakeDispatcher(
        rig.hub.db, rig.hub.app.state.notifier, http=httpx.AsyncClient(), clock=rig.clock,
        default_tz="UTC", policy=POLICY, resolver=public_dns, mailer=mail,
    )  # fmt: skip
    rig.d._secret = lambda item: PASSWORD if item == email_ring.KEYCHAIN_ITEM else None
    rig.mail = mail
    return rig


async def _agent(rig, id="alfred", w=None, tier="public"):  # noqa: F811
    await service.create_permanent(
        rig.hub.db, "test", id=id, kind="sdk_worker", tier=tier, scopes=["hub:read", "hub:send"],
        wake=w or wake(id), wake_policy=POLICY,
    )  # fmt: skip
    return await rig.dm("sender", id)


async def _alerts(rig, alert):  # noqa: F811
    rows = await rig.hub.db.fetchall(
        "SELECT body, data FROM messages WHERE room_id='dm:ayman:system' AND kind='system' ORDER BY seq"
    )
    return [r["body"] for r in rows if json.loads(r["data"] or "{}").get("alert") == alert]


async def _audit(rig):  # noqa: F811
    rows = await rig.hub.db.fetchall(
        "SELECT action, target, detail FROM audit_log WHERE action LIKE 'wake.email.%' ORDER BY at, id"
    )
    return [(r["action"], r["target"], r["detail"]) for r in rows]


async def _read(rig, room, agent="alfred"):  # noqa: F811
    top = (await rig.hub.db.fetchone("SELECT MAX(seq) s FROM messages"))["s"]
    async with rig.hub.db.write() as c:
        await c.execute(
            "UPDATE members SET last_read_seq=? WHERE room_id=? AND agent_id=?", (top, room, agent)
        )


# ---------------------------------------------------------------- the mail
async def test_a_dm_sends_one_fixed_mail_from_the_hub_account_to_the_allowlisted_address(em):
    room = await _agent(em)
    await em.say("sender", room, body=f"{SECRET} sk-live-0123456789abcdef")
    (sent,) = em.mail.sent
    assert sent == (SENDER, ALFRED_TO, "alfred", PASSWORD)
    m = message_from_string(em.mail.raw())
    assert (
        re.fullmatch(r"\[HUB\] ring alfred \d\d:\d\d:\d\d #1", m["Subject"])
        and m["From"] == SENDER
        and m["To"] == ALFRED_TO
    )
    assert m["Auto-Submitted"] is None
    assert (
        bytes(m.get_payload(decode=True) or b"").decode().strip()
        == "New Agent Hub messages are waiting for you. Please read your hub inbox and reply there."
    )
    raw = em.mail.raw()
    for leak in (SECRET, "sk-live", "sender", "dm:", PASSWORD):
        assert leak not in raw
    row = (await em.log("alfred"))[-1]
    assert (row["type"], row["ok"], row["error"], row["reason"]) == (
        "email",
        1,
        None,
        message_from_string(em.mail.raw())["Subject"],
    )
    assert PASSWORD not in json.dumps(await em.log()) and SECRET not in json.dumps(await em.log())
    assert [(a, t) for a, t, _ in await _audit(em)] == [("wake.email.sent", "alfred")]


async def test_halford_is_rung_at_his_own_address_with_his_own_subject(em):
    room = await _agent(em, "halford", wake("halford", HALFORD_TO), tier="external")
    await em.say("sender", room)
    (sent,) = em.mail.sent
    assert sent[1] == HALFORD_TO and sent[2] == "halford"
    assert message_from_string(em.mail.raw())["Subject"].startswith("[HUB] ring halford ")


async def test_each_wake_rings_only_its_own_address(em):
    a = await _agent(em, "alfred")
    h = await _agent(em, "halford", wake("halford", HALFORD_TO), tier="external")
    await em.say("sender", a)
    await em.say("sender", h)
    assert sorted((to, n) for _, to, n, _ in em.mail.sent) == [
        (ALFRED_TO, "alfred"), (HALFORD_TO, "halford"),
    ]  # fmt: skip


# ---------------------------------------------------------------- who may configure what
async def test_a_recipient_off_the_allowlist_is_refused_at_configure_time(em):
    await _agent(em, "alfred", {"type": "none"})
    with pytest.raises(service.AgentError):
        await service.set_wake_for(
            em.hub.db, "ayman", "alfred", wake("alfred", "someone.else@gmail.com"), policy=POLICY
        )
    got = await service.set_wake_for(em.hub.db, "ayman", "alfred", wake(), policy=POLICY)
    assert got is not None and got["target"] == {"name": "alfred", "to": ALFRED_TO}


async def test_missing_env_means_no_email_wakes_at_all(em):
    await _agent(em, "alfred", {"type": "none"})
    for pol in (
        WakePolicy(),  # nothing set
        WakePolicy(email=EmailPolicy.from_env(SENDER, [])),  # no recipients
        WakePolicy(email=EmailPolicy.from_env("", [ALFRED_TO])),  # no sender
    ):
        with pytest.raises(service.AgentError):
            await service.set_wake_for(em.hub.db, "ayman", "alfred", wake(), policy=pol)


async def test_sender_equal_to_recipient_is_refused(em):
    await _agent(em, "alfred", {"type": "none"})
    pol = WakePolicy(email=EmailPolicy.from_env(ALFRED_TO, [ALFRED_TO]))
    with pytest.raises(service.AgentError):
        await service.set_wake_for(em.hub.db, "ayman", "alfred", wake(), policy=pol)


async def test_only_an_admin_may_set_it(em):
    await _agent(em, "alfred", {"type": "none"})
    with pytest.raises(service.AgentError):
        await service.set_wake(
            em.hub.db, "alfred", wake(), tier="public", admin=False, policy=POLICY
        )
    with pytest.raises(service.AgentError):
        await service.set_wake(
            em.hub.db, "sender", wake(), tier="local", admin=False, policy=POLICY
        )


def test_target_validation():
    ok = validate_wake(wake(to=ALFRED_TO.upper()))
    assert ok["target"] == {"name": "alfred", "to": ALFRED_TO}  # lowercased
    for bad in (
        {"name": "alfred"},
        {"to": ALFRED_TO},
        {"name": "alfred", "to": "not an address"},
        {"name": "al fred", "to": ALFRED_TO},
        {"name": "alfred\nBcc: x@y.zz", "to": ALFRED_TO},
        {"name": "alfred", "to": ALFRED_TO, "cc": "x@y.zz"},
        {"name": "x" * 41, "to": ALFRED_TO},
    ):
        with pytest.raises(ValueError):
            validate_wake({"type": "email", "target": bad})
    with pytest.raises(ValueError):
        validate_wake({"type": "email"})


async def test_the_allowlist_is_checked_again_when_sending(em):
    room = await _agent(em)
    em.d.policy = WakePolicy(email=EmailPolicy.from_env(SENDER, ["other@gmail.com"]))
    await em.say("sender", room)
    assert em.mail.sent == []
    assert (await em.log("alfred"))[-1]["error"] == email_ring.E_CONFIG
    assert len(await _alerts(em, "doorbell_failed")) == 1


# ---------------------------------------------------------------- limits
async def test_a_burst_is_one_mail_and_the_floor_is_30_s_even_if_configured_lower(em):
    room = await _agent(
        em, "alfred", wake(min_interval_s=10) if False else {**wake(), "min_interval_s": 10}
    )
    await em.say("sender", room)
    for _ in range(3):
        em.clock.advance(5)
        await em.say("sender", room)
    assert len(em.mail.sent) == 1  # 15 s in: the floor (30) holds, the rest fold into one
    em.clock.advance(20)
    await em.d.tick()
    assert len(em.mail.sent) == 2  # past 30 s: one more mail for the folded wakes
    em.clock.advance(5)
    await em.d.tick()
    assert len(em.mail.sent) == 2  # nothing pending


async def test_the_wake_can_raise_the_floor(em):
    room = await _agent(em, "alfred", {**wake(), "min_interval_s": 300})
    await em.say("sender", room)
    em.clock.advance(200)
    await em.say("sender", room)
    assert len(em.mail.sent) == 1
    em.clock.advance(101)
    await em.d.tick()
    assert len(em.mail.sent) == 2


async def test_the_daily_cap_stops_further_mail_and_says_so_once(em):
    em.d.policy = WakePolicy(email=EmailPolicy.from_env(SENDER, [ALFRED_TO], 2))
    room = await _agent(em)
    for _ in range(4):
        await em.say("sender", room)
        em.clock.advance(120)
        await em.d.tick()
    assert len(em.mail.sent) == 2
    errs = [r["error"] for r in await em.log("alfred") if r["type"] == "email"]
    assert errs.count("daily_cap") >= 1
    assert len(await _alerts(em, "doorbell_failed")) == 1  # one line, not one per refused ring
    em.clock.advance(24 * 3600)
    await em.say("sender", room)
    assert len(em.mail.sent) == 3  # a new day: rings again


async def test_the_global_pause_sends_nothing(em):
    room = await _agent(em)
    await Limits.set_paused(em.hub.db, "ayman", True)
    await em.say("sender", room)
    assert em.mail.sent == [] and (await em.log("alfred"))[-1]["error"] == "paused"
    await Limits.set_paused(em.hub.db, "ayman", False)
    em.clock.advance(120)
    await em.say("sender", room)
    assert len(em.mail.sent) == 1


async def _msg(rig, room, sender, cause=None):  # noqa: F811
    """A message in `room` (caused_by = the id it answers), then the dispatcher is told: what the send path does."""
    from hub.db.util import new_id

    mid = new_id()
    async with rig.hub.db.write() as c:
        cur = await c.execute(
            "INSERT INTO messages(id, room_id, sender_id, kind, body, mentions, created_at, caused_by)"
            " VALUES (?,?,?,'text','x','[]','2026-11-22T12:00:00.000Z',?)",
            (mid, room, sender, cause),
        )
    assert cur.lastrowid is not None
    await rig.d.on_message(cur.lastrowid)
    return mid


async def test_a_reply_to_its_own_message_still_rings_it_exactly_once(em):
    """A Spectre<->Alfred conversation must not stall: another agent answering Alfred's message rings Alfred (the loop is bounded
    by the hop breaker, the floor, burst coalescing and the daily cap, not by who started the chain)."""
    room = await _agent(em, "alfred", {**wake(), "min_interval_s": 30})  # the 30 s floor itself
    own = await _msg(
        em, room, "alfred"
    )  # alfred's own message: never rings alfred (a sender is not a recipient)
    assert em.mail.sent == []
    await _msg(em, room, "sender", cause=own)  # the answer to it
    assert len(em.mail.sent) == 1 and em.mail.sent[0][1] == ALFRED_TO
    em.clock.advance(10)
    await _msg(
        em, room, "sender", cause=own
    )  # another answer inside the floor: folded, no second mail yet
    assert len(em.mail.sent) == 1
    em.clock.advance(25)
    await em.d.tick()  # past the floor: one mail for the folded wake
    assert len(em.mail.sent) == 2


async def test_a_six_message_back_and_forth_rings_at_most_once_per_floor_window(em):
    room = await _agent(em, "alfred", {**wake(), "min_interval_s": 30})  # the 30 s floor itself
    last = None
    for i in range(6):
        last = await _msg(em, room, "alfred" if i % 2 == 0 else "sender", cause=last)
        em.clock.advance(4)  # 24 s in all: inside one 30 s floor window
    assert (
        len(em.mail.sent) == 1
    )  # alfred's three messages never ring it; the three answers are one ring
    em.clock.advance(10)
    await em.d.tick()
    assert (
        len(em.mail.sent) == 2
    )  # the folded answers, once the window is over: still not one mail per message


# ---------------------------------------------------------------- failures
async def test_a_missing_keychain_item_fails_cleanly_with_one_alert(em):
    em.d._secret = lambda item: None
    room = await _agent(em)
    await em.say("sender", room)
    assert em.mail.sent == [] and (await em.log("alfred"))[-1]["error"] == "no_token"
    (post,) = await _alerts(em, "doorbell_failed")
    assert email_ring.KEYCHAIN_ITEM in post
    em.clock.advance(120)
    await em.say("sender", room)
    assert len(await _alerts(em, "doorbell_failed")) == 1
    assert (await _audit(em))[0] == (
        "wake.email.failed",
        "alfred",
        json.dumps({"error": "no_token"}),
    )


@pytest.mark.parametrize(
    "exc,error",
    [
        (
            smtplib.SMTPAuthenticationError(535, b"bad login " + PASSWORD.encode()),
            email_ring.E_AUTH,
        ),
        (smtplib.SMTPRecipientsRefused({ALFRED_TO: (550, b"no")}), email_ring.E_REFUSED),
        (smtplib.SMTPServerDisconnected("gone " + PASSWORD), email_ring.E_SMTP),
        (TimeoutError("timed out " + PASSWORD), email_ring.E_TIMEOUT),
        (OSError("unreachable " + PASSWORD), email_ring.E_NETWORK),
    ],
)
async def test_smtp_failures_become_a_class_and_the_password_never_leaves_the_mailer(
    em, exc, error
):
    em.mail.raises = exc
    room = await _agent(em)
    await em.say("sender", room)
    assert (await em.log("alfred"))[-1]["error"] == error
    blob = (
        json.dumps(await em.log())
        + json.dumps(await _audit(em))
        + json.dumps(await _alerts(em, "doorbell_failed"))
    )
    assert PASSWORD not in blob and error in blob
    assert len(await _alerts(em, "doorbell_failed")) == 1


async def test_after_a_refused_login_nothing_is_sent_until_the_password_changes(em):
    em.mail.raises = smtplib.SMTPAuthenticationError(535, b"bad login")
    room = await _agent(em)
    await em.say("sender", room)
    assert (await em.log("alfred"))[-1]["error"] == email_ring.E_AUTH
    tries = len(em.mail.sent)
    em.mail.raises = (
        None  # even if Gmail would accept now: the same refused password is not tried again
    )
    for _ in range(3):
        em.clock.advance(120)
        await em.say("sender", room)
    assert len(em.mail.sent) == tries == 0
    assert [r["error"] for r in await em.log("alfred") if r["type"] == "email"][1:] == [
        email_ring.E_AUTH_BLOCKED
    ] * 3
    assert len(await _alerts(em, "doorbell_failed")) == 1  # one alert, at the refusal
    row = await em.hub.db.fetchone(
        "SELECT value FROM hub_state WHERE key=?", (email_ring.AUTH_BLOCK_KEY,)
    )
    assert (
        row["value"] != PASSWORD and PASSWORD not in row["value"]
    )  # a one-way mark, never the password
    em.d._secret = lambda item: "a-new-app-password"  # the Keychain item changed: it tries again
    em.clock.advance(120)
    await em.say("sender", room)
    assert len(em.mail.sent) == 1 and em.mail.sent[0][3] == "a-new-app-password"


async def test_an_admin_clear_lifts_the_stop(em):
    em.mail.raises = smtplib.SMTPAuthenticationError(535, b"x")
    room = await _agent(em)
    await em.say("sender", room)
    em.mail.raises = None
    em.clock.advance(120)
    await em.say("sender", room)
    assert em.mail.sent == []
    async with em.hub.db.write() as c:  # what `hub agent email-ring-clear` does
        await c.execute("DELETE FROM hub_state WHERE key=?", (email_ring.AUTH_BLOCK_KEY,))
    em.clock.advance(120)
    await em.say("sender", room)
    assert len(em.mail.sent) == 1


async def test_the_stop_survives_a_hub_restart_and_other_failures_do_not_start_it(em):
    em.mail.raises = smtplib.SMTPServerDisconnected(
        "gone"
    )  # not an auth failure: no stop, the next message tries again
    room = await _agent(em)
    await em.say("sender", room)
    em.mail.raises = None
    em.clock.advance(120)
    await em.say("sender", room)
    assert len(em.mail.sent) == 1
    em.mail.raises = smtplib.SMTPAuthenticationError(535, b"x")
    em.clock.advance(120)
    await em.say("sender", room)
    d2 = WakeDispatcher(  # a restarted dispatcher on the same database
        em.hub.db, em.hub.app.state.notifier, http=httpx.AsyncClient(), clock=em.clock, default_tz="UTC",
        policy=POLICY, resolver=public_dns, mailer=em.mail,
    )  # fmt: skip
    d2._secret = em.d._secret
    em.mail.raises = None
    em.clock.advance(120)
    em.d = d2
    await em.say("sender", room)
    assert len(em.mail.sent) == 1  # still stopped


def test_classify_never_returns_exception_text():
    assert email_ring.classify(RuntimeError("x " + PASSWORD)) == email_ring.E_NETWORK


# ---------------------------------------------------------------- lapse
async def test_a_lapse_is_one_alert_and_no_second_mail_and_a_read_resets_it(em):
    em.d.retry_schedule = ()  # this test is the lapse path; RING-RETRY has its own tests (test_ring_retry.py)
    room = await _agent(em)
    await em.say("sender", room)
    em.clock.advance(19 * 60)
    await em.d.tick()
    assert await _alerts(em, "doorbell_lapsed") == []
    em.clock.advance(2 * 60)
    await (
        em.d.tick()
    )  # 21 min unread: straight to the alert, no reminder mail (it would start another run)
    (alert,) = await _alerts(em, "doorbell_lapsed")
    assert "ring mail" in alert and len(em.mail.sent) == 1
    for _ in range(3):
        em.clock.advance(400)
        await em.d.tick()
    assert len(await _alerts(em, "doorbell_lapsed")) == 1
    await _read(em, room)
    await em.d.tick()
    em.clock.advance(6 * 3600)  # sooner it is not said again
    await em.say("sender", room)
    em.clock.advance(21 * 60)
    await em.d.tick()
    assert len(await _alerts(em, "doorbell_lapsed")) == 2 and len(em.mail.sent) == 2


@pytest.mark.parametrize("restart", [False, True])
async def test_a_second_lapse_within_six_hours_is_told_when_they_are_over_if_it_lasts(
    em, restart, monkeypatch
):
    em.d.retry_schedule = ()
    room = await _agent(em)
    for _ in range(2):
        await em.say("sender", room)
        em.clock.advance(21 * 60)
        await em.d.tick()
        assert len(await _alerts(em, "doorbell_lapsed")) == 1
        if _ == 0:
            await _read(em, room)
            await em.d.tick()
            em.clock.advance(400)
    writes, write = [], em.d.db.write
    monkeypatch.setattr(em.d.db, "write", lambda *a, **k: writes.append(1) or write(*a, **k))
    for _ in range(3600):  # this runs every second, and an open write holds up the whole hub
        em.clock.advance(1)
        await em.d._check_lapses_inner()
    assert em.d._lapsed and not writes
    told = []
    for _ in range(30):  # nobody writes to it and it reads nothing
        em.clock.advance(3600)
        if restart:
            em.d._lapsed.clear()
            em.d._lapse_loaded = False
            await em.d._load_lapses()
        await em.d.tick()
        told.append(len(await _alerts(em, "doorbell_lapsed")))
    assert told[3] == 1 and told[4] == 2 and told[-1] == 2


async def test_no_alert_when_it_reads_in_time(em):
    room = await _agent(em)
    await em.say("sender", room)
    em.clock.advance(5 * 60)
    await _read(em, room)
    em.clock.advance(30 * 60)
    await em.d.tick()
    assert await _alerts(em, "doorbell_lapsed") == []


# ---------------------------------------------------------------- the CLI
def test_the_cli_sets_an_email_wake(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from hub.cli import app

    db = str(tmp_path / "cli.db")
    monkeypatch.setenv("HUB_EMAIL_RING_FROM", SENDER)
    monkeypatch.setenv("HUB_EMAIL_RING_TO", f"{ALFRED_TO},{HALFORD_TO}")
    r = CliRunner()
    assert r.invoke(app, ["init", "--db", db]).exit_code == 0
    assert (
        r.invoke(
            app,
            [
                "agent",
                "create",
                "alfred",
                "--kind",
                "sdk_worker",
                "--tier",
                "public",
                "--db",
                db,
            ],
        ).exit_code
        == 0
    )
    ok = r.invoke(app, ["agent", "wake", "alfred", "--email-to", ALFRED_TO, "--db", db])
    assert ok.exit_code == 0 and "email wake set" in ok.output
    bad = r.invoke(app, ["agent", "wake", "alfred", "--email-to", "x@evil.com", "--db", db])
    assert bad.exit_code == 2
    assert r.invoke(app, ["agent", "wake", "alfred", "--db", db]).exit_code == 2  # say what to do
    assert r.invoke(app, ["agent", "wake", "alfred", "--clear", "--db", db]).exit_code == 0


async def test_every_ring_is_its_own_gmail_conversation(em):
    room = await _agent(em, "alfred", wake("alfred", ALFRED_TO))
    for _ in range(2):
        await em.say("sender", room)
        em.clock.advance(120)
        await em.d.tick()
    assert len(em.mail.sent) == 2
    msgs = [message_from_string(em.mail.raw(i)) for i in (0, 1)]
    subjects = [m["Subject"] for m in msgs]
    assert subjects[0] != subjects[1] and subjects[0].endswith("#1") and subjects[1].endswith("#2")
    assert all(x.startswith("[HUB] ring alfred ") for x in subjects)
    assert msgs[0]["Message-ID"] and msgs[0]["Message-ID"] != msgs[1]["Message-ID"]
    for m in msgs:
        assert m["In-Reply-To"] is None and m["References"] is None
        assert m["Message-ID"].endswith("@" + SENDER.split("@")[1] + ">")
