"""hub/facts/service.py on a real migrated database: who may set a fact, what each decision does to the tables, questions, undo,
forgetting and reading. Names and numbers are made up."""

from __future__ import annotations

import asyncio
import itertools
import json
import re
from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from hub.db.util import new_id
from hub.facts import service
from hub.facts.rules import Category, Kind
from hub.rooms.errors import HubError
from tests.facts.world import ALICE, AYMAN, BOB, HOME, NOW, ON, ctx, day

NO = pytest.raises(HubError)


# ---- the hub decides whose word it is
async def test_his_own_session_is_his_word(w):
    out = await w.remember(AYMAN)
    assert out.result == "saved"
    (f,) = await w.rows("SELECT * FROM facts")
    assert (f["source"], f["said_by"], f["said_at"], f["value"]) == ("owner", "ayman", service.iso(NOW), "ended")  # fmt: skip
    assert (f["category"], f["check_by"]) == ("venture", None)  # an end is not asked about


async def test_a_message_of_his_is_his_word_from_the_moment_he_said_it(w):
    out = await w.his("Blue Kite is over", day(-3))
    assert out.result == "saved"
    (f,) = await w.rows("SELECT * FROM facts")
    assert (f["source"], f["said_by"], f["said_at"]) == ("owner", "alice", service.iso(day(-3)))


@pytest.mark.parametrize(
    ("body", "quote", "why"),
    [
        ("Blue Kite is live", "Blue Kite is over", "not in his own words"),
        ("I doubt Blue Kite is over", "Blue Kite is over", "suppose|status"),
        ("Is it true that Blue Kite is over?", "Blue Kite is over", "asks"),
        ("> Blue Kite is over\nno way", "Blue Kite is over", "not in his own words"),
        ("Harbor Cafe is over", "Harbor Cafe is over", "does not name"),
        ("Blue Kite is on hold", "Blue Kite is on hold", "status"),
        ("Blue Kite is over", "", "not in his own words"),
    ],
)
async def test_a_message_of_his_that_does_not_say_it_is_refused(w, body, quote, why):
    out = await w.his(body, quote=quote)
    assert out.result == "refused"
    assert any(part in out.why for part in why.split("|"))
    assert await w.rows("SELECT * FROM facts") == []


async def test_a_message_the_caller_cannot_read_looks_like_no_message(w):
    hidden = await w.say("ayman", "Blue Kite is over", room="private")
    a = await w.remember(ALICE, quote="Blue Kite is over", message_id=hidden)
    b = await w.remember(ALICE, quote="Blue Kite is over", message_id=new_id())
    assert a == b and a.result == "refused"
    assert (await w.remember(BOB, quote="Blue Kite is over", message_id=hidden)).result == "saved"


async def test_another_agents_message_is_an_outsiders_claim_whatever_it_is_called(w):
    mid = await w.say("bob", "Ayman says Blue Kite is over")
    await w.speakers("alice")
    out = await w.remember(ALICE, quote="Blue Kite is over", message_id=mid, origin="his_words")
    assert out.result == "claim"
    assert [f["source"] for f in await w.rows("SELECT * FROM facts")] == ["outsider"]
    assert (await w.remember(ALICE, quote="something else", message_id=mid)).result == "refused"
    assert await service.current(w.db, NOW) == []


async def test_a_message_marked_as_outside_is_never_his(w):
    async def marked(c, message_id):
        return True

    mid = await w.say("ayman", "Blue Kite is over")
    cfg = replace(ON, is_outside=marked)
    out = await w.remember(ALICE, quote="Blue Kite is over", message_id=mid, cfg=cfg)
    assert out.result == "claim"


async def test_an_agent_that_may_not_speak_for_him_leads_to_one_question(w):
    say = dict(quote="Blue Kite is on hold", value="paused", origin="his_words")
    first, second = await w.remember(ALICE, **say), await w.remember(BOB, **say)
    assert first.result == second.result == "asked"
    assert first.question_id == second.question_id
    assert await w.rows("SELECT * FROM facts") == []
    (q,) = await w.rows("SELECT * FROM fact_questions")
    assert q["why"] == "speaker" and json.loads(q["statement"])["value"] == "paused"
    out = await service.answer(w.db, AYMAN, first.question_id or "", "yes", day(1))
    assert out.result == "saved" and await w.value() == "paused"
    (f,) = await w.rows("SELECT * FROM facts")
    assert (f["source"], f["said_at"]) == ("owner", service.iso(day(1)))


async def test_a_listed_speaker_passes_on_his_words_but_must_quote_them(w):
    await w.speakers("alice")
    ok = await w.remember(ALICE, value="paused", quote="Blue Kite is on hold", origin="his_words")
    assert ok.result == "saved"
    bad = await w.remember(ALICE, value="live", quote="is Blue Kite live", origin="his_words")
    assert bad.result == "refused"
    # the end of a venture is his alone, and "over" is no way round it
    for value in ("ended", "over", "closed"):
        out = await w.remember(ALICE, value=value, quote="Blue Kite is over", origin="his_words", category=Category.OTHER)  # fmt: skip
        assert out.result == "asked"
    assert [q["why"] for q in await w.rows("SELECT why FROM fact_questions")] == ["sensitive"]
    assert await w.value() == "paused"


@pytest.mark.parametrize("origin", ["system", "signed", "note"])
async def test_a_system_a_paper_or_a_note_counts_only_from_a_listed_speaker(w, origin):
    kw = dict(attribute="flight", subject="ayman", value="AB1234 at 9:40", kind=Kind.OBSERVED, origin=origin)  # fmt: skip
    assert (await w.remember(ALICE, **kw)).result == "claim"
    await w.speakers("alice")
    assert (await w.remember(ALICE, **kw)).result == "saved"
    assert [f["source"] for f in await w.rows("SELECT source FROM facts ORDER BY rowid")] == ["guess", origin]  # fmt: skip


async def test_a_guess_and_an_outsider_are_claims_kept_once_and_never_shown(w):
    for _ in range(2):
        assert (await w.remember(ALICE)).result == "claim"
        assert (await w.remember(ALICE, value="live", origin="outside")).result == "claim"
    assert len(await w.rows("SELECT * FROM facts WHERE state='claim'")) == 2
    assert await service.current(w.db, NOW) == []
    view = await service.subject_view(w.db, "BK", NOW)
    assert view and "ended" not in view["text"]
    # about nobody we know: not a question, not a claim
    assert (await w.remember(ALICE, subject="Red Lantern")).result == "ignored"


async def test_only_he_names_the_speakers(w):
    for who in (ALICE, ctx("bob", "admin")):
        with NO:
            await service.set_speakers(w.db, who, ["alice"], NOW)
    for bad in ("spectre", "nobody", "ayman"):
        with NO:
            await service.set_speakers(w.db, AYMAN, [bad], NOW)
    await service.set_speakers(w.db, AYMAN, ["alice"], NOW)


async def test_an_agent_cannot_rename_a_fact_into_a_kind_that_needs_less(w):
    await w.speakers("alice")
    kw = dict(subject="ayman", attribute="deploys")
    await w.remember(AYMAN, value="ask me first", category=Category.PERMISSION, **kw)
    out = await w.remember(ALICE, value="go ahead", quote="from now on I let agents go ahead", origin="his_words", now=day(1), **kw)  # fmt: skip
    assert out.result == "asked"
    out = await w.remember(ALICE, value="go ahead", kind=Kind.OBSERVED, origin="system", now=day(2), **kw)  # fmt: skip
    assert out.result == "asked"
    assert await w.value("deploys", "ayman") == "ask me first"


# ---- what is never stored
SECRETS = [
    "card 4111 1111 1111 1111",
    "4111-1111-1111-1111 12 29",
    "4111111111111111",
    "SSN 123-45-6789",
    "ssn is 123456789",
    "sk-ant-" + "a1" * 15,
    "password: hunter22",
    "a\u200bb",
    "a\x07b",
]


@pytest.mark.parametrize("text", SECRETS)
async def test_a_secret_is_refused_and_never_repeated(w, text, caplog):
    before = await w.dump()
    for kw in ({"value": text}, {"quote": text}, {"subject": text}):
        out = await w.remember(AYMAN, **{"attribute": "note", **kw})
        assert out.result == "refused" and text not in out.why
    assert await w.dump() == before
    assert text not in caplog.text
    assert text not in json.dumps(await w.rows("SELECT * FROM audit_log"))


async def test_numbers_that_are_no_card_and_the_limits(w):
    ok = dict(attribute="note", subject="ayman")
    long = {**ok, "attribute": "a" * 40}
    assert (await w.remember(AYMAN, value="order 4111 1111 1111 1112", **ok)).result == "saved"
    assert (await w.remember(AYMAN, value="v" * 300, quote="q" * 500, **long)).result == "saved"
    for kw in (
        {"value": "v" * 301}, {"value": " "}, {"quote": "q" * 501}, {"attribute": "a" * 41},
        {"attribute": "Not Snake"}, {"attribute": ""}, {"subject": "--"}, {"origin": "me"},
        {"valid_from": day(2), "valid_to": day(1)}, {"valid_to": NOW.replace(tzinfo=None)},
    ):  # fmt: skip
        assert (await w.remember(AYMAN, **{"value": "x", **ok, **kw})).result == "refused", kw


async def test_a_status_is_one_of_three_words(w):
    assert (await w.remember(AYMAN, value="shut")).result == "refused"
    assert (await w.remember(AYMAN, value="On Hold")).result == "saved"
    assert await w.value() == "paused"


# ---- names
async def test_an_unknown_name_is_asked_about_once_and_remembered(w):
    out = await w.his("Blue Kyte is over", day(-1), subject="Blue Kyte")
    assert out.result == "asked"
    (q,) = await w.rows("SELECT * FROM fact_questions")
    assert q["why"] == "name" and json.loads(q["statement"])["near"] == ["Blue Kite"]
    again = await w.his("Blue-Kyte is over", day(-1), subject="blue-kyte")
    assert again.question_id == q["id"]
    for bad in ("maybe", "2026-07-01", "new:planet"):
        with NO:
            await service.answer(w.db, AYMAN, q["id"], bad, NOW)
    out = await service.answer(w.db, AYMAN, q["id"][-6:], "BK", NOW)
    assert out.result == "saved" and await w.value() == "ended"
    assert (await w.his("Blue Kyte is on hold", day(1), "paused", subject="Blue Kyte")).result == "saved"  # fmt: skip
    assert len(await w.rows("SELECT * FROM fact_questions")) == 1


@pytest.mark.parametrize("reply", ["yes", "id"])
async def test_a_name_can_be_answered_with_yes_or_an_id(w, reply):
    out = await w.remember(AYMAN, subject="Blue Kyte")
    text = "yes" if reply == "yes" else w.bk
    assert (await service.answer(w.db, AYMAN, out.question_id, text, NOW)).result == "saved"
    assert await w.value() == "ended"


async def test_a_name_answer_does_not_make_an_old_message_todays_word(w):
    asked = await w.his("Blue Kyte is live", day(-30), "live", subject="Blue Kyte")
    await w.remember(AYMAN)
    out = await service.answer(w.db, AYMAN, asked.question_id, "Blue Kite", day(1))
    assert out.result == "history" and await w.value() == "ended"


async def test_a_new_subject_by_answer_or_at_once_by_him(w):
    asked = await w.remember(AYMAN, subject="Red Lantern", value="live")
    assert asked.result == "asked"
    out = await service.answer(w.db, AYMAN, asked.question_id, "new:project", NOW)
    assert out.result == "saved"
    out = await w.remember(AYMAN, subject="Green Door", value="live", new_subject_kind="venture")
    assert out.result == "saved"
    mid = await w.say("ayman", "Tin Roof is live")
    kw = dict(subject="Tin Roof", value="live", quote="Tin Roof is live", message_id=mid)
    assert (await w.remember(ALICE, new_subject_kind="venture", **kw)).result == "asked"
    out = await w.remember(ctx("bob", "admin"), new_subject_kind="venture", **kw)
    assert out.result == "saved"
    names = {s["name"]: s["kind"] for s in await w.rows("SELECT * FROM fact_subjects")}
    assert names["Red Lantern"] == "project" and names["Tin Roof"] == "venture"


async def test_names_belong_to_one_subject(w):
    with NO:
        await service.add_subject(w.db, AYMAN, "Green Door", "venture", ["bk"], NOW)
    assert not await w.rows("SELECT * FROM fact_subjects WHERE name='Green Door'")
    with NO:
        await service.add_subject(w.db, AYMAN, "Blue Kite", "person", [], NOW)
    with NO:
        await service.add_subject(w.db, ALICE, "Green Door", "venture", [], NOW)
    more = await service.add_subject(w.db, AYMAN, "blue kite", "venture", ["The Kite"], NOW)
    assert more == {"id": w.bk, "name": "Blue Kite", "kind": "venture"}
    assert [s["name"] for s in await service.find(w.db, "the-kite", NOW)] == ["Blue Kite"]


# ---- every action, applied and read back
async def test_set_replaces_and_writes_down_both_sides(w):
    await w.his("Blue Kite is live", day(-5), "live")
    await w.his("Blue Kite is over", day(-2))
    assert await w.value() == "ended" and await w.past() == [("live", "replaced")]
    (h,) = await w.rows("SELECT * FROM fact_history")
    assert h["ended_at"] == service.iso(day(-2))
    first, second = await w.rows("SELECT * FROM fact_changes ORDER BY rowid")
    assert first["before"] is None and json.loads(first["after"])["value"] == "live"
    assert json.loads(second["before"])["value"] == "live"
    assert json.loads(second["after"])["value"] == "ended"


async def test_confirm_renews_the_date_and_takes_the_better_evidence(w):
    await w.speakers("alice")
    kw = dict(subject="ayman", attribute="editor", value="vim")
    await w.remember(ALICE, origin="note", now=day(-9), **kw)
    async with w.db.write() as c:
        await c.execute("UPDATE facts SET unconfirmed_since=?", (service.iso(day(-1)),))
    assert (await w.remember(AYMAN, **kw)).result == "confirmed"
    (f,) = await w.rows("SELECT * FROM facts")
    assert (f["source"], f["said_at"], f["unconfirmed_since"]) == ("owner", service.iso(NOW), None)
    assert f["check_by"] == service.iso(day(90))
    # a later note that agrees does not renew his word, or his next one would come too late
    assert (await w.remember(ALICE, origin="note", now=day(5), **kw)).result == "confirmed"
    assert (await w.rows("SELECT * FROM facts"))[0]["said_at"] == service.iso(NOW)
    assert len(await w.rows("SELECT * FROM fact_changes")) == 1


async def test_confirm_can_bring_an_end_date(w):
    await w.remember(AYMAN, value="paused")
    assert (await w.remember(AYMAN, value="paused", valid_to=day(10), now=day(1))).result == "confirmed"  # fmt: skip
    (f,) = await w.rows("SELECT * FROM facts")
    assert f["valid_to"] == service.iso(day(10))
    (_, change) = await w.rows("SELECT * FROM fact_changes ORDER BY rowid")
    await service.undo(w.db, AYMAN, change["id"], day(2))
    assert (await w.rows("SELECT * FROM facts"))[0]["valid_to"] is None
    assert await w.past() == []
    # an end that has passed ends it now
    await w.remember(AYMAN, value="paused", valid_to=day(2), now=day(3))
    assert await w.value() is None and await w.past() == [("paused", "ended")]


async def test_history_files_what_is_late_or_over_once(w):
    await w.remember(AYMAN)
    for _ in range(2):
        out = await w.his("Blue Kite is live", day(-50), "live")
        assert out.result == "history"
    trip = dict(subject="ayman", attribute="location", category=Category.TEMPORARY)
    out = await w.remember(AYMAN, value="Shelbyville", valid_to=day(-1), **trip)
    assert out.result == "history"
    assert await w.past() == [("live", "late"), ("Shelbyville", "ended")]
    assert await w.value() == "ended"


async def test_a_scheduled_fact_starts_by_itself_and_shows_only_then(w):
    await w.remember(AYMAN, value="Springfield", now=day(-1), **HOME)
    out = await w.remember(AYMAN, value="Shelbyville", valid_from=day(10), **HOME)
    assert out.result == "scheduled"
    moved = await w.remember(AYMAN, value="shelbyville", valid_from=day(12), now=day(1), **HOME)
    assert moved.result == "scheduled"
    assert len(await w.rows("SELECT * FROM facts WHERE state='scheduled'")) == 1
    await service.settle(w.db, day(11))
    assert [f["value"] for f in await service.current(w.db, day(11))] == ["Springfield"]
    await service.settle(w.db, day(13))
    assert [f["value"] for f in await service.current(w.db, day(13))] == ["shelbyville"]
    assert await w.past() == [("Springfield", "replaced")]
    before = await w.dump()
    await service.settle(w.db, day(13))
    assert await w.dump() == before


async def test_a_newer_word_beats_a_scheduled_fact(w):
    await w.remember(AYMAN, value="Shelbyville", valid_from=day(10), **HOME)
    await w.remember(AYMAN, value="Springfield", now=day(3), **HOME)
    await service.settle(w.db, day(11))
    assert await w.value("home", "ayman") == "Springfield"
    assert await w.past() == [("Shelbyville", "late")]


async def test_a_trip_hides_nothing_and_home_is_there_when_it_ends(w):
    await w.remember(AYMAN, value="Springfield", **HOME)
    trip = dict(subject="ayman", attribute="location", category=Category.TEMPORARY)
    asked = await w.remember(AYMAN, value="Shelbyville", **trip)
    assert asked.result == "asked"
    with NO:
        await service.answer(w.db, AYMAN, asked.question_id, "yes", NOW)
    out = await service.answer(w.db, AYMAN, asked.question_id, "2026-06-20", NOW, "America/Chicago")
    assert out.result == "saved"
    (f,) = await w.rows("SELECT valid_to FROM facts WHERE attribute='location'")
    assert f["valid_to"] == "2026-06-21T05:00:00.000Z"  # the end of that day where he is
    # a read never shows what is over, moved or not
    assert [f["attribute"] for f in await service.current(w.db, day(7))] == ["home"]
    await service.settle(w.db, day(7))
    assert await w.past() == [("Shelbyville", "ended")]
    (change,) = await w.rows("SELECT * FROM fact_changes WHERE after IS NULL")
    with NO:
        await service.undo(w.db, AYMAN, change["id"], day(8))


async def test_a_clash_asks_and_his_answer_settles_it(w):
    await w.speakers("alice")
    kw = dict(subject="ayman", attribute="editor")
    await w.remember(AYMAN, value="vim", **kw)
    out = await w.remember(ALICE, value="emacs", origin="note", now=day(1), **kw)
    assert out.result == "asked" and await w.value("editor", "ayman") == "vim"
    out = await service.answer(w.db, AYMAN, out.question_id, "no", day(2))
    assert await w.value("editor", "ayman") == "vim"
    again = await w.remember(ALICE, value="emacs", origin="note", now=day(3), **kw)
    # he says something himself: the question is moot
    await w.remember(AYMAN, value="nano", now=day(4), **kw)
    with NO:
        await service.answer(w.db, AYMAN, again.question_id, "yes", day(5))
    assert await w.value("editor", "ayman") == "nano"


async def test_recheck_opens_no_question(w):
    await w.speakers("alice")
    kw = dict(subject="ayman", attribute="flight", kind=Kind.OBSERVED)
    await w.remember(ALICE, value="9:40", origin="system", **kw)
    out = await w.remember(AYMAN, value="10:40", now=day(1), **kw)
    assert out.result == "recheck"
    assert await w.value("flight", "ayman") == "9:40"
    assert await w.rows("SELECT * FROM fact_questions") == []
    assert [f["value"] for f in await w.rows("SELECT * FROM facts WHERE state='claim'")] == ["10:40"]  # fmt: skip


async def test_a_check_question_is_answered_with_yes_no_or_a_date(w):
    for i, reply in enumerate(("yes", "no", "2026-12-01")):
        await w.remember(AYMAN, value="live", now=day(i))
        (f,) = await w.rows("SELECT * FROM facts")
        qid = new_id()
        async with w.db.write() as c:  # as the nightly run opens it
            await c.execute(
                "INSERT INTO fact_questions(id, topic, why, subject_id, fact_id, created_at) VALUES (?,?,'check',?,?,?)",
                (qid, f"check:{w.bk}:status", w.bk, f["id"], service.iso(day(i))),
            )
        await service.answer(w.db, AYMAN, qid, reply, day(i))
        assert await w.value() == (None if reply == "no" else "live")
    assert (await w.rows("SELECT valid_to FROM facts"))[0]["valid_to"] == "2026-12-02T00:00:00.000Z"


# ---- order and concurrency
async def in_order(w, order, statements):
    async with w.db.write() as c:
        for t in ("facts", "fact_history", "fact_changes"):
            await c.execute(f"DELETE FROM {t}")
    for i in order:
        value, mid = statements[i]
        kw = dict(subject="ayman", attribute="city", quote=f"I moved to {value}", message_id=mid)
        out = await w.remember(ALICE, value=value, **kw)
        assert out.result in ("saved", "history", "confirmed")
    return await w.value("city", "ayman"), {v for v, _ in await w.past()}


async def test_the_order_of_arrival_does_not_matter(w):
    cities = ["Springfield", "Shelbyville", "Ogdenville", "Brockway", "Capital"]
    said = [(v, await w.say("ayman", f"I moved to {v}", day(i - 9))) for i, v in enumerate(cities)]
    for order in itertools.permutations(range(5)):
        assert await in_order(w, order, said) == ("Capital", set(cities[:4])), order


async def test_nor_does_it_when_he_goes_back_to_an_earlier_value(w):
    cities = ["Springfield", "Shelbyville", "Springfield", "Ogdenville", "Shelbyville"]
    said = [(v, await w.say("ayman", f"I moved to {v}", day(i - 9))) for i, v in enumerate(cities)]
    for order in itertools.permutations(range(5)):
        value, past = await in_order(w, order, said)
        # whether the earlier stay in the value that is current now is in history does depend on the order
        assert value == "Shelbyville" and past - {value} == {"Springfield", "Ogdenville"}, order


async def test_two_at_once_leave_one_current_row(w):
    a, b = await w.say("ayman", "Blue Kite is over", day(-1)), await w.say("ayman", "Blue Kite is live", day(-2))  # fmt: skip
    outs = await asyncio.gather(
        w.remember(ALICE, value="live", quote="Blue Kite is live", message_id=b),
        w.remember(BOB, value="ended", quote="Blue Kite is over", message_id=a),
    )
    assert all(o.result in ("saved", "history") for o in outs)
    assert len(await w.rows("SELECT * FROM facts WHERE state='current'")) == 1
    assert await w.value() == "ended"


# ---- undo
async def test_undo_restores_and_the_same_message_cannot_bring_it_back(w):
    await w.his("Blue Kite is live", day(-5), "live")
    await w.his("Blue Kite is over", day(-2))
    first, second = await w.rows("SELECT * FROM fact_changes ORDER BY rowid")
    with NO:  # not the latest one
        await service.undo(w.db, AYMAN, first["id"], NOW)
    with NO:
        await service.undo(w.db, ALICE, second["id"], NOW)
    with NO:
        await service.undo(w.db, ctx("bob", "admin"), second["id"], NOW)
    await service.undo(w.db, AYMAN, second["id"][-6:], NOW)
    assert await w.value() == "live" and await w.past() == [("ended", "undone")]
    with NO:  # twice
        await service.undo(w.db, AYMAN, second["id"], NOW)
    assert (await w.his("Blue Kite is over", day(-2))).result == "ignored"
    assert await w.value() == "live"
    await service.undo(w.db, AYMAN, first["id"], NOW)
    assert await w.value() is None
    # said again after the undo, it counts
    assert (await w.his("Blue Kite is over", day(1), now=day(1))).result == "saved"


# ---- forgetting
async def test_forget_leaves_nothing_but_a_hash(w):
    await w.his("Blue Kite is live", day(-5), "live")
    await w.his("Blue Kite is over", day(-2))
    await w.remember(AYMAN, subject="ayman", attribute="role", value="founder of Blue-Kite")
    await w.remember(AYMAN, subject="Harbor Cafe", attribute="owner", value="bought by bk")
    await w.remember(AYMAN, subject="Harbor Cafe", attribute="note", value="line one", quote="like Blue Kite")  # fmt: skip
    await w.remember(AYMAN, subject="Harbor Cafe", value="live")
    await w.remember(AYMAN, subject="Blue Kyte")
    async with w.db.write() as c:
        await c.execute("INSERT INTO fact_years VALUES (?, 2024, 'status live; BK bought')", (w.hc,))  # fmt: skip
        await c.execute("INSERT OR REPLACE INTO fact_cards VALUES (1, 'LIVE: Blue Kite', 'h', '')")
    counts = await service.forget(w.db, AYMAN, "blue kite", NOW)
    assert counts["subjects"] == 1 and counts["years"] == 1 and counts["questions"] == 1
    assert all(isinstance(v, int) for v in counts.values())
    left = (await w.dump()).casefold()
    for name in ("blue kite", "blue-kite", "bluekite"):
        assert name not in left
    assert not re.search(r"\bbk\b", left)  # as a word: two letters also turn up inside a random id
    assert await w.value(subject=w.hc) == "live"  # and nothing else is gone
    audits = json.dumps(await w.rows("SELECT * FROM audit_log")).casefold()
    assert "kite" not in audits and "live" not in audits

    # an agent, his old message and a value that names it are ignored without a word about why
    old = await w.his("Blue Kite is over", day(-2))
    guess = await w.remember(ALICE, subject="Harbor Cafe", attribute="note", value="was Blue Kite")
    assert old.result == guess.result == "ignored" and old.why == guess.why
    assert "forg" not in old.why
    # his own new word revives it
    out = await w.remember(AYMAN, new_subject_kind="venture", now=day(1))
    assert out.result == "saved"
    assert (await w.his("Blue Kite is live", day(2), "live", now=day(2))).result == "saved"


async def test_forgetting_a_phrase_and_what_cannot_be_forgotten(w):
    await w.remember(AYMAN, value="Springfield", **HOME)
    for bad in ("ayman", "Ayman", "a", "--"):
        with NO:
            await service.forget(w.db, AYMAN, bad, NOW)
    with NO:
        await service.forget(w.db, ctx("bob", "admin"), "Springfield", NOW)
    # a field's own name is not a mention of it
    assert sum((await service.forget(w.db, AYMAN, "owner", NOW)).values()) == 0
    counts = await service.forget(w.db, AYMAN, "Springfield", NOW)
    assert counts["facts"] == 1 and counts["changes"] == 1 and counts["subjects"] == 0


# ---- reading
async def test_what_an_agent_reads_about_a_subject(w):
    await w.his("Blue Kite is live", day(-200), "live")
    await w.his("Blue Kite is over", day(-100))
    view = await service.subject_view(w.db, "bk", NOW)
    assert view and view["text"].splitlines() == [
        "Blue Kite (venture), also BK",
        "status: ended (since 2026-03-07)",
    ]
    full = await service.subject_view(w.db, "bk", NOW, history=True)
    assert full and "PAST status: live" in full["text"]
    for i in range(12):
        await w.remember(AYMAN, attribute=f"note_{i}", value="v" * 290)
    long = await service.subject_view(w.db, "bk", NOW, history=True)
    assert long and len(long["text"]) <= 1500 and long["text"].endswith("(more was left out)")
    assert await service.subject_view(w.db, "nobody", NOW) is None


async def test_a_fact_past_its_check_date_says_so(w):
    await w.his("Blue Kite is live", day(-100), "live")
    view = await service.subject_view(w.db, "bk", NOW)
    assert view and "live (since 2026-03-07, unconfirmed since 2026-06-05)" in view["text"]


async def test_the_days_an_agent_reads_are_his(w):
    """Ayman reads it too, when he searches the board. A trip ends at his midnight, which is the next day in UTC; an evening is too."""
    tz = ZoneInfo("America/Chicago")
    evening = datetime(2026, 6, 14, 21, tzinfo=tz)
    for ends in (datetime(2026, 6, 21, tzinfo=tz), datetime(2026, 6, 20, 18, tzinfo=tz)):
        await w.remember(
            AYMAN, subject="ayman", attribute="location", value="Denver", category=Category.TEMPORARY,
            valid_from=evening, valid_to=ends,
        )  # fmt: skip
        view = await service.subject_view(w.db, "ayman", NOW)
        assert view and "Denver (since 2026-06-14, until 2026-06-20)" in view["text"], view


async def test_priorities_come_first_and_find_knows_nicknames(w):
    await w.remember(AYMAN, value="Springfield", **HOME)
    await w.remember(AYMAN, subject="ayman", attribute="top", value="ship", category=Category.PRIORITY)  # fmt: skip
    assert [f["attribute"] for f in await service.current(w.db, NOW)] == ["top", "home"]
    assert [f["attribute"] for f in await service.current(w.db, NOW, w.bk)] == []
    for query in ("BK", "kite", "Blue Kyte"):
        assert [s["id"] for s in await service.find(w.db, query, NOW)] == [w.bk]
    assert await service.find(w.db, "zz", NOW) == []


# ---- modes
async def test_off_is_the_default_and_the_table_beats_the_setting(w):
    with NO:
        await w.remember(AYMAN, cfg=service.Config())
    async with w.db.write() as c:
        await service.put_state(c, service.MODE_KEY, "off", NOW)
    with NO:
        await w.remember(AYMAN, cfg=ON)


async def test_shadow_runs_everything_and_leaves_no_trace(w):
    await w.remember(AYMAN, value="live", valid_to=day(1))
    before, audits = await w.dump(), len(await w.rows("SELECT * FROM audit_log"))
    shadow = service.Config(mode="shadow")
    results = [
        (await w.remember(AYMAN, now=day(2), cfg=shadow)),
        (await w.remember(AYMAN, subject="Red Lantern", new_subject_kind="venture", cfg=shadow)),
        (await w.remember(AYMAN, subject="Blue Kyte", cfg=shadow)),
        (await w.remember(ALICE, cfg=shadow)),
        (await w.remember(AYMAN, attribute="No", cfg=shadow)),
    ]
    assert [o.result for o in results] == ["saved", "saved", "asked", "claim", "refused"]
    assert all(o.fact_id is o.question_id is None for o in results)
    assert await w.dump() == before
    assert len(await w.rows("SELECT * FROM audit_log")) == audits
    (state,) = await w.rows("SELECT value FROM hub_state WHERE key='facts_shadow'")
    assert json.loads(state["value"]) == {"saved": 2, "asked": 1, "claim": 1, "refused": 1}
