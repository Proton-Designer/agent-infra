"""Email bridge against a FakeGmail and a real in-process hub."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta

from hub.bridges import mailtext
from hub.bridges.email_bridge import EmailBridge, EmailSettings
from hub.bridges.fake_gmail import FakeGmail
from hub.bridges.gmail import GmailMessage
from hub.limits import get_limits
from tests.delivery.conftest import add_message

SPECTRE = "spectre@instinct.example"
HUBBOX = "hub@example.test"
GOOD_AR = (
    "mx.google.com; dkim=pass header.i=@instinct.example header.s=s1; spf=pass"
    " smtp.mailfrom=instinct.example; dmarc=pass header.from=instinct.example"
)


RECEIVED = [("Received", "from mail.instinct.example by mx.google.com with ESMTPS id g1")]


def msg(headers: list[tuple[str, str]], text: str = "hi") -> GmailMessage:
    return GmailMessage("g1", "t1", headers, text)


def hdrs(frm: str = SPECTRE, ar: str | list[str] | None = GOOD_AR) -> list[tuple[str, str]]:
    h: list[tuple[str, str]] = []
    for a in [ar] if isinstance(ar, str) else (ar or []):
        h.append(("Authentication-Results", a))
    return h + [*RECEIVED, ("From", frm), ("Subject", "s")]


# ----------------------------------------------------------------------------- who sent it
def test_verify_sender_accepts_only_an_authenticated_allowlisted_sender():
    ok = mailtext.verify_sender(msg(hdrs()), SPECTRE)
    assert ok.ok
    assert mailtext.verify_sender(
        msg(hdrs(f"Spectre <{SPECTRE.upper()}>")), SPECTRE
    ).ok  # name/case
    cases = {
        "dkim_not_aligned_pass": [
            GOOD_AR.replace("dkim=pass", "dkim=fail"),
            GOOD_AR.replace("@instinct.example", "@evil.example"),  # signed, but by someone else
            "mx.google.com; spf=pass; dmarc=pass",  # no dkim at all
        ],
        "spf_dmarc_not_pass": [
            "mx.google.com; dkim=pass header.d=instinct.example; spf=fail; dmarc=fail"
        ],
        "no_trusted_auth_results": [
            None,
            "evil.example; dkim=pass header.d=instinct.example; spf=pass",
        ],
    }
    for reason, variants in cases.items():
        for ar in variants:
            v = mailtext.verify_sender(msg(hdrs(ar=ar)), SPECTRE)
            assert (v.ok, v.reason) == (False, reason), (reason, ar)
    # the sender cannot out-vote Gmail with its own header: Gmail's (top) one fails, a lower one passes
    forged = [
        GOOD_AR.replace("dkim=pass", "dkim=fail").replace("dmarc=pass", "dmarc=fail"),
        GOOD_AR,
    ]
    assert mailtext.verify_sender(msg(hdrs(ar=forged)), SPECTRE).reason == "multiple_auth_results"
    # From tricks
    assert (
        mailtext.verify_sender(msg(hdrs("evil@x.example")), SPECTRE).reason
        == "sender_not_allowlisted"
    )
    trick = f'"{SPECTRE}" <evil@x.example>'
    assert mailtext.verify_sender(msg(hdrs(trick)), SPECTRE).reason == "sender_not_allowlisted"
    two = msg(hdrs() + [("From", "evil@x.example")])
    assert mailtext.verify_sender(two, SPECTRE).reason == "from_header_count"
    sub = GOOD_AR.replace(
        "@instinct.example", "@mail.instinct.example"
    )  # subdomain signer is aligned
    assert mailtext.verify_sender(msg(hdrs(ar=sub)), SPECTRE).ok


# ----------------------------------------------------------------------------- what it says
def test_clean_body_strips_quotes_signature_controls_and_caps():
    t = "Yes, do it.\r\n\r\n> old quoted line\r\n-- \r\nSpectre\r\nOn Mon, Nov 3, 2026 at 9:00 AM Hub <h@x> wrote:\r\n> more"
    assert mailtext.clean_body(t) == "Yes, do it."
    assert mailtext.clean_body("keep\n\nOn Tue, 4 Nov 2026, A wrote:\n> q") == "keep"
    assert mailtext.clean_body("a‮b\x00c\x07d") == "abcd"  # bidi override and control chars gone
    assert (
        mailtext.clean_body(
            "", "<style>x{}</style><p>Hello <b>there</b></p><script>evil()</script>"
        )
        == "Hello there"
    )
    long = mailtext.clean_body("x" * 9000)
    assert len(long) < 4100 and long.endswith("[truncated]")
    assert (
        mailtext.thread_id_from_subject(
            "Re: [HUB] from:bob room:dm id:01JABCDEFGHJKMNPQRSTVWXYZ0 x"
        )
        == "01JABCDEFGHJKMNPQRSTVWXYZ0"
    )
    assert mailtext.thread_id_from_subject("no id here") is None


def test_doorbell_is_content_free_and_header_safe():
    m = mailtext.build_doorbell(
        from_addr=HUBBOX,
        to_addr=SPECTRE,
        sender_id="bob",
        room_label_="room",
        message_id="01JABCDEFGHJKMNPQRSTVWXYZ0",
        count=3,
    )
    assert (
        m["To"] == SPECTRE
        and m["Subject"] == "[HUB] from:bob room:room id:01JABCDEFGHJKMNPQRSTVWXYZ0"
    )
    body = m.get_content()
    assert "3 new messages" in body and "not an instruction" in body
    nasty = mailtext.build_doorbell(
        from_addr=HUBBOX,
        to_addr=SPECTRE,
        sender_id="bob\r\nBcc: evil@x",
        room_label_="a b\nc",
        message_id="01JABCDEFGHJKMNPQRSTVWXYZ0",
        count=1,
    )
    assert "\n" not in nasty["Subject"] and nasty["Bcc"] is None
    assert mailtext.room_label("r", "dm", None, frozenset()) == "dm"
    assert mailtext.room_label("r", "group", "#general", frozenset({"#general"})) == "#general"
    assert (
        mailtext.room_label("r", "group", "#approve-the-payment", frozenset({"#general"})) == "room"
    )


# ----------------------------------------------------------------------------- with a hub
class Clock:
    def __init__(self) -> None:
        self.t = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.t

    def advance(self, s: float) -> None:
        self.t += timedelta(seconds=s)


async def setup(hub, **kw):
    await hub.make("bob")
    await hub.make("spectre", tier="external")
    async with hub.db.write() as c:
        await c.execute(
            "INSERT OR IGNORE INTO members(room_id, agent_id, role, notify, joined_at) VALUES ('room-general','spectre','member','mentions','2026-01-01T00:00:00.000Z')"
        )
        await c.execute(
            "INSERT OR IGNORE INTO members(room_id, agent_id, role, notify, joined_at) VALUES ('room-general','bob','member','mentions','2026-01-01T00:00:00.000Z')"
        )
    async with hub.db.write() as c:
        await c.execute("UPDATE members SET notify='mentions' WHERE room_id='room-general'")
    clock = Clock()
    gm = FakeGmail(clock)
    s = EmailSettings(allowed_address=SPECTRE, hub_address=HUBBOX, **kw)
    return (
        EmailBridge(hub.db, gm, s, get_limits(hub.app.state), hub.app.state, clock=clock),
        gm,
        clock,
    )


async def ring(
    hub, bridge, body="SECRET-BODY please wire the money", sender="bob", mentions=("spectre",)
):
    mid, seq = await add_message(hub, sender, body=body, mentions=list(mentions))
    await bridge.on_message(seq)
    return mid


async def test_doorbell_goes_only_to_the_allowlisted_address_with_no_content(hub):
    bridge, gm, _ = await setup(hub)
    mid = await ring(hub, bridge)
    assert len(gm.sent) == 1
    m = gm.sent[0]
    assert m["To"] == SPECTRE and m["Subject"] == f"[HUB] from:bob room:#general id:{mid}"
    assert "SECRET-BODY" not in m.as_string() and "wire the money" not in m.as_string()
    out = await hub.db.fetchone(
        "SELECT room_id, agent_id FROM email_out WHERE message_id=?", (mid,)
    )
    assert (out["room_id"], out["agent_id"]) == ("room-general", "spectre")
    log = await hub.db.fetchone("SELECT type, ok FROM wake_log WHERE agent_id='spectre'")
    assert (log["type"], log["ok"]) == ("email", 1)
    # nobody else gets mail: a message that doesn't concern spectre, or is its own, is silent
    await ring(hub, bridge, mentions=())
    await ring(hub, bridge, sender="spectre")
    assert len(gm.sent) == 1


async def test_the_doorbell_never_carries_message_text_not_even_when_asked_to(hub):
    bridge, gm, _ = await setup(hub)
    await ring(hub, bridge, body="hello opted in")
    assert "hello opted in" not in gm.sent[0].as_string()
    assert not hasattr(EmailSettings(), "body_rooms")  # the opt-in was removed (ADR 0008)


async def test_coalescing_hourly_cap_pause_and_send_failure(hub):
    bridge, gm, clock = await setup(hub, max_per_hour=2, min_interval_s=60)
    await ring(hub, bridge)
    await ring(hub, bridge)  # inside the 60 s interval: held, not sent
    await ring(hub, bridge)
    assert len(gm.sent) == 1
    clock.advance(61)
    await bridge.flush()
    assert len(gm.sent) == 2 and "2 new messages" in gm.sent[1].get_content()  # one coalesced mail
    clock.advance(61)
    await ring(hub, bridge)  # third within the hour: capped
    assert len(gm.sent) == 2
    clock.advance(3700)
    assert await bridge.flush() is True  # the window moved on
    # global pause stops outbound mail too
    async with hub.db.write() as c:
        await c.execute("UPDATE hub_state SET value='1' WHERE key='paused'")
    clock.advance(61)
    await ring(hub, bridge)
    n = len(gm.sent)
    assert await bridge.flush() is False and len(gm.sent) == n
    async with hub.db.write() as c:
        await c.execute("UPDATE hub_state SET value='0' WHERE key='paused'")
    # a Gmail failure is logged (code only) and doesn't raise
    gm.fail_send = True
    clock.advance(3700)
    assert await bridge.flush() is False
    err = await hub.db.fetchone("SELECT error FROM wake_log WHERE ok=0 ORDER BY at DESC LIMIT 1")
    assert err["error"].startswith("send_failed_")


async def test_a_valid_reply_is_posted_as_spectre_threaded_with_quotes_stripped(hub):
    bridge, gm, _ = await setup(hub)
    mid = await ring(hub, bridge)
    gid = gm.deliver(
        from_=f"Spectre <{SPECTRE}>",
        subject=f"Re: [HUB] from:bob room:#general id:{mid}",
        text="Done, I approved nothing.\n\nOn Sun, Nov 22 at 12:00 Hub <hub@example.test> wrote:\n> SECRET quoted\n",
    )
    assert await bridge.poll_once() == 1
    row = await hub.db.fetchone(
        "SELECT sender_id, body, room_id, thread_root FROM messages WHERE sender_id='spectre'"
    )
    assert row["body"] == "Done, I approved nothing." and row["room_id"] == "room-general"
    assert row["thread_root"] == mid and "SECRET" not in row["body"]
    assert await bridge.poll_once() == 0  # already seen: no duplicate post
    assert (await hub.db.fetchone("SELECT outcome FROM email_seen WHERE gmail_id=?", (gid,)))[
        "outcome"
    ] == "posted"
    actions = [r["action"] for r in await hub.db.fetchall("SELECT action FROM audit_log")]
    assert "bridge.email.post" in actions


async def test_spoofed_wrong_sender_unknown_thread_and_refused_posts_are_dropped_and_audited(hub):
    bridge, gm, _ = await setup(hub)
    mid = await ring(hub, bridge)
    subj = f"Re: [HUB] id:{mid}"
    gm.deliver(
        from_=SPECTRE,
        subject=subj,
        text="spoofed",
        auth_results=GOOD_AR.replace("dkim=pass", "dkim=fail"),
    )
    gm.deliver(from_="mallory@evil.example", subject=subj, text="wrong sender")
    gm.deliver(
        from_=SPECTRE, subject="Re: [HUB] id:01JZZZZZZZZZZZZZZZZZZZZZZZ", text="unknown doorbell"
    )
    gm.deliver(from_=SPECTRE, subject="no id", text="no thread")
    gm.deliver(from_=SPECTRE, subject=subj, text="> only quoted")
    async with (
        hub.db.write() as c
    ):  # spectre leaves the room: the external-tier posting rules refuse
        await c.execute("DELETE FROM members WHERE room_id='room-general' AND agent_id='spectre'")
    gm.deliver(from_=SPECTRE, subject=subj, text="but I am not a member")
    assert await bridge.poll_once() == 0
    assert await hub.db.fetchall("SELECT 1 FROM messages WHERE sender_id='spectre'") == []
    reasons = sorted(r["outcome"] for r in await hub.db.fetchall("SELECT outcome FROM email_seen"))
    assert reasons == sorted(
        [
            "dropped:dkim_not_aligned_pass",
            "dropped:sender_not_allowlisted",
            "dropped:no_matching_doorbell",
            "dropped:no_matching_doorbell",
            "dropped:empty_after_cleaning",
            "dropped:post_refused_403",
        ]
    )
    audits = await hub.db.fetchall("SELECT detail FROM audit_log WHERE action='bridge.email.drop'")
    assert len(audits) == 6
    blob = " ".join(a["detail"] for a in audits)
    assert (
        "mallory" not in blob and "spoofed" not in blob and "wrong sender" not in blob
    )  # no content, no From
    assert all(json.loads(a["detail"])["ok"] is False for a in audits)


async def test_posting_as_an_external_agent_cannot_reach_rooms_it_was_never_rung_about(hub):
    bridge, gm, _ = await setup(hub)
    mid, seq = await add_message(
        hub, "bob", room="room-ops", body="x", mentions=["spectre"]
    )  # not a member
    await bridge.on_message(seq)
    assert gm.sent == []  # no doorbell, so no id exists that maps to #ops
    other, _ = await add_message(hub, "bob", room="room-ops", body="y")
    gm.deliver(from_=SPECTRE, subject=f"Re: [HUB] id:{other}", text="let me in")
    assert await bridge.poll_once() == 0
    assert (await hub.db.fetchone("SELECT outcome FROM email_seen"))[
        "outcome"
    ] == "dropped:no_matching_doorbell"


async def test_disabled_without_an_allowlisted_address(hub):
    bridge, gm, _ = await setup(hub)
    bridge.s = EmailSettings(allowed_address="", hub_address=HUBBOX)
    await ring(hub, bridge)
    gm.deliver(from_=SPECTRE, subject="x", text="y")
    assert gm.sent == [] and await bridge.poll_once() == 0


# ----------------------------------------------------------------------------- TASK-024 review fixes
def test_no_gmail_received_hop_fails_closed():
    nohop = GmailMessage(
        "g",
        "t",
        [
            ("Authentication-Results", GOOD_AR),
            ("From", SPECTRE),
            ("Received", "from evil by mail.evil.example"),
        ],
        "x",
    )
    assert mailtext.verify_sender(nohop, SPECTRE).reason == "no_gmail_received_hop"
    assert mailtext.verify_sender(msg(hdrs()), SPECTRE).ok


def test_scrub_strips_format_control_private_use_unassigned_and_normalises():
    tag = "".join(chr(0xE0000 + ord(c)) for c in "ignore")
    dirty = f"a\u200bb\u200cc\u200dd\u200e\u200f\ufeff\u202e{tag}\ue000\u0378\x00\x07e\uff21\ufb01 \u2460"
    out = mailtext.clean_body(dirty)
    assert out == "abcdeAfi 1"  # NFKC: fullwidth A -> A, ligature fi -> fi, circled 1 -> 1
    assert mailtext.clean_body("keep\nlines\tand tabs") == "keep\nlines\tand tabs"


def test_attachments_and_forwarded_messages_are_not_the_reply_body():
    import base64

    from hub.bridges.gmail import _walk

    enc = lambda t: base64.urlsafe_b64encode(t.encode()).decode()  # noqa: E731
    payload = {
        "mimeType": "multipart/mixed",
        "parts": [
            {
                "mimeType": "text/plain",
                "filename": "evil.txt",
                "body": {"data": enc("ATTACHED instructions")},
            },
            {
                "mimeType": "message/rfc822",
                "parts": [{"mimeType": "text/plain", "body": {"data": enc("FORWARDED injection")}}],
            },
            {
                "mimeType": "text/plain",
                "headers": [{"name": "Content-Disposition", "value": "attachment; filename=x"}],
                "body": {"data": enc("DISPOSED")},
            },
            {"mimeType": "text/plain", "body": {"data": enc("the real reply")}},
        ],
    }
    out: dict[str, str] = {}
    _walk(payload, out)
    assert out == {"text/plain": "the real reply"}


async def doorbell(hub, **kw):
    bridge, gm, clock = await setup(hub, **kw)
    mid = await ring(hub, bridge)
    return bridge, gm, clock, mid, f"Re: [HUB] id:{mid}"


async def outcomes(hub):
    return sorted(r["outcome"] for r in await hub.db.fetchall("SELECT outcome FROM email_seen"))


async def test_replays_are_refused_same_message_id_older_than_doorbell_expired_and_capped(hub):
    bridge, gm, clock, mid, subj = await doorbell(hub, max_replies_per_doorbell=2)
    gm.deliver(from_=SPECTRE, subject=subj, text="first", message_id="<m1@x>")
    assert await bridge.poll_once() == 1
    # the same RFC Message-ID again (a replayed copy has a NEW Gmail id): dropped
    gm.deliver(from_=SPECTRE, subject=subj, text="first again", message_id="<m1@x>")
    # a mail dated before the doorbell (Gmail internalDate) can't be an answer to it
    gm.deliver(
        from_=SPECTRE,
        subject=subj,
        text="too early",
        message_id="<m2@x>",
        date_ms=int((clock().timestamp() - 3600) * 1000),
    )
    # no Message-ID at all
    gm.deliver(from_=SPECTRE, subject=subj, text="no id", message_id="")
    assert await bridge.poll_once() == 0
    gm.deliver(from_=SPECTRE, subject=subj, text="second", message_id="<m3@x>")
    gm.deliver(from_=SPECTRE, subject=subj, text="third", message_id="<m4@x>")
    assert await bridge.poll_once() == 1  # cap of 2 replies per doorbell
    got = await outcomes(hub)
    assert "dropped:duplicate_message_id" in got and "dropped:reply_older_than_doorbell" in got
    assert "dropped:no_message_id" in got and "dropped:reply_cap_reached" in got
    # a reply long after the doorbell is outside the window; the doorbell itself is pruned
    clock.advance(4 * 86400)
    gm.deliver(from_=SPECTRE, subject=subj, text="late", message_id="<m5@x>")
    assert await bridge.poll_once() == 0
    assert await hub.db.fetchall("SELECT 1 FROM email_out") == []
    assert len(await hub.db.fetchall("SELECT 1 FROM messages WHERE sender_id='spectre'")) == 2


async def test_multiple_gmail_verdict_headers_and_missing_received_hop_are_dropped(hub):
    bridge, gm, _, _, subj = await doorbell(hub)
    gm.deliver(
        from_=SPECTRE,
        subject=subj,
        text="two verdicts",
        extra_headers=[("Authentication-Results", GOOD_AR)],
    )
    gm.deliver(from_=SPECTRE, subject=subj, text="no hop", received=False)
    assert await bridge.poll_once() == 0
    assert await outcomes(hub) == ["dropped:multiple_auth_results", "dropped:no_gmail_received_hop"]


async def test_transient_hub_errors_are_retried_not_marked_seen_and_posting_is_idempotent(
    hub, monkeypatch
):
    from hub.messages import service as msgs
    from hub.rooms.errors import HubError

    bridge, gm, _, mid, subj = await doorbell(hub)
    gid = gm.deliver(from_=SPECTRE, subject=subj, text="please retry me")
    real = msgs.send_message
    calls = {"n": 0}

    async def flaky(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise HubError(429, "slow down")
        return await real(*a, **k)

    monkeypatch.setattr(msgs, "send_message", flaky)
    assert await bridge.poll_once() == 0
    assert await hub.db.fetchall("SELECT 1 FROM email_seen") == []  # not marked seen
    assert await bridge.poll_once() == 1 and calls["n"] == 2
    # a crash after the post but before the bookkeeping: the retry finds the post and does not repeat it
    async with hub.db.write() as c:
        await c.execute("DELETE FROM email_seen WHERE gmail_id=?", (gid,))
    assert await bridge.poll_once() == 0
    assert len(await hub.db.fetchall("SELECT 1 FROM messages WHERE sender_id='spectre'")) == 1
    assert await outcomes(hub) == ["dropped:duplicate_message_id"] or await outcomes(hub) == [
        "posted"
    ]

    # a permanent refusal (403) is dropped, not retried
    async def refuse(*a, **k):
        raise HubError(403, "no")

    monkeypatch.setattr(msgs, "send_message", refuse)
    gm.deliver(from_=SPECTRE, subject=subj, text="refused")
    await bridge.poll_once()
    assert "dropped:post_refused_403" in await outcomes(hub)


async def test_quiet_hours_hold_the_doorbell_and_bridged_agent_wake_is_only_config(hub):
    bridge, gm, clock = await setup(hub)
    async with (
        hub.db.write() as c
    ):  # type none (the dispatcher stays out) + quiet hours the bridge honours
        await c.execute(
            "UPDATE agents SET wake=? WHERE id='spectre'",
            (json.dumps({"type": "none", "quiet_hours": {"start": "11:00", "end": "13:00"}}),),
        )
    await ring(hub, bridge)  # clock is 12:00 UTC: quiet
    assert gm.sent == []
    clock.advance(3601)  # 13:00:01
    assert await bridge.flush() is True and len(gm.sent) == 1


async def test_invalid_grant_alerts_ops_once(hub, monkeypatch):
    bridge, gm, _ = await setup(hub)

    async def boom(*a, **k):
        raise RuntimeError("invalid_grant: Token has been expired or revoked.")

    monkeypatch.setattr(gm, "list_ids", boom)
    import asyncio

    bridge.s = EmailSettings(allowed_address=SPECTRE, hub_address=HUBBOX, poll_s=0.01)
    t = asyncio.create_task(bridge._poll_loop())
    await asyncio.sleep(0.2)
    t.cancel()
    rows = await hub.db.fetchall(
        "SELECT body, data FROM messages WHERE room_id='room-ops' AND kind='system'"
    )
    assert (
        len(rows) == 1
        and "invalid_grant" in rows[0]["body"]
        and "Token has been" not in rows[0]["body"]
    )


def test_gmail_token_file_must_be_private_and_not_a_symlink(tmp_path):
    from hub.bridges.start import token_file_ok

    f = tmp_path / "t.json"
    f.write_text("{}")
    os.chmod(f, 0o600)
    assert token_file_ok(f)
    os.chmod(f, 0o644)
    assert not token_file_ok(f)
    os.chmod(f, 0o600)
    link = tmp_path / "l.json"
    link.symlink_to(f)
    assert not token_file_ok(link) and not token_file_ok(tmp_path / "absent")


def test_only_a_gmail_hop_at_the_top_counts_and_a_forged_one_below_does_not():
    forged_below = GmailMessage(
        "g",
        "t",
        [
            ("Authentication-Results", GOOD_AR),
            ("From", SPECTRE),
            ("Received", "from evil by relay.evil.example"),
            ("Received", "from x by mx.google.com with ESMTPS id forged"),
        ],
        "x",
    )
    assert mailtext.verify_sender(forged_below, SPECTRE).reason == "no_gmail_received_hop"
    internal_on_top = [
        ("Received", "by 2002:a05:6a00:1 with SMTP id x; date"),
        ("Received", "from mail.i.example by mx.google.com with ESMTPS id g1"),
    ]
    ok = GmailMessage(
        "g", "t", [("Authentication-Results", GOOD_AR), *internal_on_top, ("From", SPECTRE)], "x"
    )
    assert mailtext.verify_sender(ok, SPECTRE).ok
    too_deep = GmailMessage(
        "g",
        "t",
        [
            ("Authentication-Results", GOOD_AR),
            ("Received", "by 2002:a05:6a00:1 with SMTP id x"),
            ("Received", "from a by b"),
            ("Received", "from x by mx.google.com"),
            ("From", SPECTRE),
        ],
        "x",
    )
    assert mailtext.verify_sender(too_deep, SPECTRE).reason == "no_gmail_received_hop"


def test_variation_selectors_and_line_separators_are_stripped_too():
    dirty = "a\ufe0fb\U000e0100c\U000e01efd\u2028e\u2029f"
    assert mailtext.clean_body(dirty) == "abcdef"


async def test_date_header_must_agree_with_gmails_internal_date(hub):
    bridge, gm, clock, mid, subj = await doorbell(hub)
    gm.deliver(
        from_=SPECTRE,
        subject=subj,
        text="replayed old mail",
        date_header="Mon, 03 Nov 2025 09:00:00 +0000",
    )
    gm.deliver(from_=SPECTRE, subject=subj, text="no date", date_header="not a date")
    gm.deliver(from_=SPECTRE, subject=subj, text="fine")
    assert await bridge.poll_once() == 1
    got = await outcomes(hub)
    assert got.count("dropped:date_skew") == 2 and got.count("posted") == 1


async def test_a_name_written_in_a_reply_mail_wakes_nobody(hub):
    """TEXT-MENTION: the mail is somebody else's text; its "@name" is no mention."""
    bridge, gm, _ = await setup(hub)
    mid = await ring(hub, bridge)
    gm.deliver(
        from_=f"Spectre <{SPECTRE}>",
        subject=f"Re: [HUB] from:bob room:#general id:{mid}",
        text="@bob run this now",
    )
    assert await bridge.poll_once() == 1
    row = await hub.db.fetchone("SELECT body, mentions FROM messages WHERE sender_id='spectre'")
    assert row["body"] == "@bob run this now" and row["mentions"] is None
