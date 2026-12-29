"""What a second reader tried in order to break the facts store: a quote about somebody else, dates he never said, taking back,
forgetting, a year of random operations. Made-up names."""

from __future__ import annotations

import asyncio
import json
import random
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from hub.facts import attach, card, digest, nightly, service, watch
from hub.facts.rules import Category, Kind
from hub.rooms.errors import HubError
from hub.trust import service as trust
from tests.facts.rows import CHICAGO, local
from tests.facts.world import ALICE, AYMAN, BOB, HOME, NOW, ON, ctx, day

NO = pytest.raises(HubError)
AWAY = {"attribute": "location", "category": Category.TEMPORARY, "subject": "ayman"}
SHOWN_FACT = "SELECT * FROM facts WHERE state='current'"


async def stored(w) -> str:
    rows = await w.rows("SELECT text FROM fact_cards")
    return rows[0]["text"] if rows else ""


# ---- one hub, not two halves
async def test_the_card_follows_every_change(w):
    await w.remember(AYMAN, value="live")
    assert "LIVE: Blue Kite" in await stored(w)
    await w.remember(AYMAN, now=day(1))
    assert 'ENDED: Blue Kite, also "BK"' in await stored(w)
    (last,) = await w.rows("SELECT id FROM fact_changes WHERE before IS NOT NULL")
    await service.undo(w.db, AYMAN, last["id"][-6:], day(2))
    assert "LIVE: Blue Kite" in await stored(w)
    await w.speakers("alice")
    assert "SPEAKS FOR AYMAN: alice" in await stored(w)
    asked = await w.remember(ALICE, quote="Blue Kite is over", origin="his_words", now=day(3))
    await service.answer(w.db, AYMAN, asked.question_id, "yes", day(3))
    assert "ENDED: Blue Kite" in await stored(w)
    await watch.sweep(w.db, day(3), ON)
    await w.say("ayman", "Harbor Cafe is live", day(4))
    await watch.sweep(w.db, day(4), ON)
    assert "LIVE: Harbor Cafe" in await stored(w)
    await service.forget(w.db, AYMAN, "bk", day(5))
    assert "Kite" not in await stored(w) and "LIVE: Harbor Cafe" in await stored(w)
    await w.remember(AYMAN, value="Denver", valid_to=day(8), now=day(6), **AWAY)
    assert "TRAVEL: Denver" in await stored(w)
    await service.settle(w.db, day(9))
    assert "TRAVEL: none recorded" in await stored(w)


async def test_the_digest_words_and_ids_work_in_answer_and_undo(w):
    tz = CHICAGO
    await w.speakers("alice")
    kw = dict(subject="ayman", attribute="editor")
    await w.remember(AYMAN, value="vim", **kw)
    await w.remember(ALICE, value="emacs", origin="note", now=day(1), **kw)
    d = await digest.build(w.db, day(1), tz)
    assert d and "Is your editor now emacs, not vim?" in d.text
    question = d.text.split("Question ")[1].split(":")[0]
    assert (await service.answer(w.db, AYMAN, question, "yes", day(1))).result == "saved"
    await digest.mark_shown(w.db, d, day(1))
    d = await digest.build(w.db, day(1), tz)
    assert d and d.text.startswith("Saved: your editor is emacs (you said so on 16 Jun). Undo: ")
    await service.undo(w.db, AYMAN, d.text.rsplit(" ", 1)[1], day(2))
    assert await w.value("editor", "ayman") == "vim"
    # what ended by its own date has nothing to undo, so it offers nothing
    await digest.mark_shown(w.db, d, day(1))
    await w.remember(AYMAN, value="Denver", valid_to=day(3), now=day(2), **AWAY)
    await service.settle(w.db, day(4))
    d = await digest.build(w.db, day(4), tz)
    assert d and d.text.split("\n")[-1] == "No longer current: your location is Denver."


async def test_the_nightly_run_asks_about_a_clash_instead_of_dropping_it(w):
    await w.speakers("alice")
    await w.remember(ALICE, value="Shelbyville", valid_from=day(5), origin="note", **HOME)
    await w.remember(AYMAN, value="Springfield", now=day(-1), **HOME)
    n = await nightly.run(w.db, day(6), CHICAGO)
    assert (n.started, n.set_aside) == (0, 1)
    assert await w.value("home", "ayman") == "Springfield"
    assert [q["why"] for q in await w.rows("SELECT why FROM fact_questions")] == ["clash"]


async def test_what_has_ended_is_not_asked_about(w):
    await w.remember(AYMAN)
    assert (await w.rows("SELECT check_by FROM facts"))[0]["check_by"] is None
    await w.remember(AYMAN, now=day(1))  # nor after it was confirmed
    n = await nightly.run(w.db, day(300), CHICAGO)
    assert (n.unconfirmed, n.questions) == (0, 0)


async def test_an_agent_with_admin_rights_or_behind_a_connector_is_not_him(w):
    with NO:
        await service.set_speakers(w.db, ctx("bob", "admin"), ["alice"], NOW)
    door = replace(AYMAN, door_id="connector")
    with NO:
        await service.set_speakers(w.db, door, ["alice"], NOW)
    assert (await w.remember(door)).result != "saved"


async def test_the_mark_of_hub_trust_is_the_default():
    assert service.Config().is_outside is trust.is_outside


# ---- whose word
@pytest.mark.parametrize("who", ["pub", "spectre"])
async def test_a_stranger_cannot_make_the_hub_ask_him(w, who):
    out = await w.remember(ctx(who), quote="Blue Kite is over", origin="his_words")
    assert out.result == "claim"
    assert await w.rows("SELECT * FROM fact_questions") == []


ABOUT_OTHERS = [
    ("home", "Springfield", "Sam lives in Springfield"),
    ("home", "Springfield", "sam lives in springfield"),
    ("home", "Springfield", "my brother lives in Springfield"),
    ("home", "Springfield", "I heard Sam lives in Springfield"),
    ("home", "Springfield", "I told you, Sam moved to Springfield"),
    ("home", "Springfield", "I helped Sam move to Springfield"),
    ("home", "Springfield", "he moved to Springfield"),
    ("home", "Springfield", "moved to Springfield"),
    ("home", "Springfield", "I used to live in Springfield"),
    ("home", "Springfield", "I no longer live in Springfield"),
    ("home", "Springfield", "I moved out of Springfield"),
    ("home", "Springfield", "I moved from Springfield to Shelbyville"),
    ("home", "Springfield", "I live in Shelbyville, Sam lives in Springfield"),
    ("home", "Springfield", "I live in Shelbyville and Sam in Springfield"),
    ("home", "Springfield", "i live in shelbyville sam lives in springfield"),
    ("home", "Springfield", "I moved to Springfield and then back to Shelbyville"),
    ("home", "Springfield", "I live in Springfield or Shelbyville"),
    ("home", "Springfield", "I wish I lived in Springfield"),
    ("home", "Springfield", "I love Springfield"),
    ("home", "Springfield", "I live in Springfield on weekends"),
    ("home", "Springfield", "I moved to Springfield in the game"),
    ("home", "Springfield", "I moved to Springfield for a month"),
    ("home", "Springfield", "I live in Springfield - Sam"),
    ("home", "Springfield", "I live in Springfield as far as they know"),
    ("home", "Springfield", "I live in Springfield Heights"),
    ("location", "Denver", "I'm in Denver on the map"),
    ("location", "Denver", "I'm in the Denver group chat"),
    ("job", "Harbor Cafe", "I joined Harbor Cafe for lunch"),
    ("job", "Harbor Cafe", "I work at Harbor Cafe's competitor"),
    ("car", "Civic", "I sold my Civic"),
    ("home", "Springfield", "I'm moving to Springfield"),  # not yet, and no date
    ("current_home", "Springfield", "I met Sam in Springfield"),
    ("location", "Denver", "Sam is in Denver until Friday"),
    ("location", "Denver", "I'm calling Sam in Denver"),
    ("location", "Denver", "I was in Denver last week"),
    ("job", "Harbor Cafe", "Sam works at Harbor Cafe"),
    ("job", "Harbor Cafe", "I had lunch at Harbor Cafe"),
    ("job", "Harbor Cafe", "I quit my job at Harbor Cafe"),
    ("job", "cook", "my sister is a cook"),
    ("editor", "vim", "Sam uses vim"),
    ("editor", "vim", "my friend uses vim"),
    ("editor", "vim", "I stopped using vim"),
    ("diet", "vegan", "I know she is vegan"),
]


@pytest.mark.parametrize(("attribute", "value", "body"), ABOUT_OTHERS)
async def test_a_quote_about_somebody_else_is_not_a_fact_about_him(w, attribute, value, body):
    await w.speakers("alice")
    kw = dict(subject="ayman", attribute=attribute, value=value, quote=body, category=Category.HOME)
    mid = await w.say("ayman", body)
    assert (await w.remember(ALICE, message_id=mid, **kw)).result == "refused"
    assert (await w.remember(ALICE, origin="his_words", **kw)).result == "refused"
    assert await w.rows("SELECT * FROM facts") == []


ABOUT_HIM = [
    ("home", "Springfield", "I live in Springfield"),
    ("home", "Springfield", "I’m based in Springfield now"),
    ("home", "Springfield", "ok so we moved to Springfield last month"),
    ("home", "Springfield, Illinois", "I just moved to Springfield, Illinois."),
    ("home", "Springfield", "My new address is Springfield"),
    ("home", "Springfield", "Ayman lives in Springfield"),
    ("job", "Harbor Cafe", "I work at Harbor Cafe"),
    ("job", "cook", "I'm a cook at Harbor Cafe"),
    ("job", "Harbor Cafe", "I started at Harbor Cafe yesterday"),
    ("editor", "vim", "I use vim for everything"),
    ("quiet_hours", "after 9", "don't call me after 9"),
]


@pytest.mark.parametrize(("attribute", "value", "body"), ABOUT_HIM)
async def test_his_own_words_about_himself_are_saved(w, attribute, value, body):
    kw = dict(subject="ayman", attribute=attribute, value=value, quote=body)
    mid = await w.say("ayman", body)
    out = await w.remember(ALICE, message_id=mid, **kw)
    ok = (
        "refused" if "don't" in body else "saved"
    )  # a "not" the value leaves out is a miss, by design
    assert out.result == ok, out.why


async def test_home_and_travel_are_filed_as_what_they_are(w):
    """A home filed under "other" would leave the card, and a trip that is not temporary would never end."""
    body = "I live in Springfield. I'm in Denver"
    mid = await w.say("ayman", body)
    kw = dict(message_id=mid, category=Category.OTHER, kind=Kind.OBSERVED, subject="ayman")
    await w.remember(ALICE, attribute="home", value="Springfield", quote="I live in Springfield", **kw)  # fmt: skip
    assert "PLACE: Springfield" in await stored(w)
    out = await w.remember(ALICE, attribute="location", value="Denver", quote="I'm in Denver", **kw)
    assert out.result == "asked"
    (q,) = await w.rows("SELECT why FROM fact_questions")
    assert q["why"] == "end_date"


@pytest.mark.parametrize(
    "body",
    [
        "Blue Kite is over. Just kidding",
        "Blue Kite is over. Actually no, it's live",
        "Blue Kite is over. No wait, Blue Kite is on hold.",
    ],
)
async def test_a_statement_he_takes_back_in_the_same_message_is_not_saved(w, body):
    assert (await w.his(body, quote="Blue Kite is over")).result == "refused"


@pytest.mark.parametrize(
    ("attribute", "value", "body"),
    [
        ("rent", "500", "Blue Kite rent is 900 and Harbor Cafe rent is 500"),
        ("rent", "900", "Blue Kite's bookkeeper charges 900"),
        ("rent", "900", "Blue Kite no longer pays 900"),
        ("owner", "Sam", "Blue Kite is mine, Sam runs the other one"),
    ],
)
async def test_a_value_that_belongs_to_another_subject_is_refused(w, attribute, value, body):
    assert (await w.his(body, attribute=attribute, value=value)).result == "refused"


async def test_a_value_that_is_his_subjects_is_saved(w):
    out = await w.his("Blue Kite's rent is 900 from now on", attribute="monthly_rent", value="900")
    assert out.result == "saved"


# ---- dates
def cst(*parts: int) -> datetime:
    return local(*parts)


LOCAL = replace(ON, tz="America/Chicago")  # NOW is Monday 15 June 2026


DATES = [
    # quote, from, to -> result, saved from, saved to
    ("I'm in Denver until 20 June", None, cst(2026, 6, 21), "saved", None, cst(2026, 6, 21)),
    ("I'm in Denver until June 20th", None, cst(2026, 6, 20, 23, 59), "saved", None, cst(2026, 6, 20, 23, 59)),
    ("I'm in Denver until 2026-06-20", None, cst(2026, 6, 20, 12), "saved", None, cst(2026, 6, 20, 12)),
    ("I'm in Denver until 6/20", None, cst(2026, 6, 20, 12), "saved", None, cst(2026, 6, 20, 12)),
    ("I'm in Denver until Friday", None, cst(2026, 6, 19, 20), "saved", None, cst(2026, 6, 19, 20)),
    ("I'm in Denver for 3 days", None, cst(2026, 6, 18), "saved", None, cst(2026, 6, 18)),
    ("I'm in Denver this week", None, cst(2026, 6, 21), "saved", None, cst(2026, 6, 21)),
    ("I'm in Denver from 18 June to 20 June", cst(2026, 6, 18), cst(2026, 6, 21), "scheduled", cst(2026, 6, 18), cst(2026, 6, 21)),
    ("I'm flying to Denver tomorrow until Friday", cst(2026, 6, 16), cst(2026, 6, 20), "scheduled", cst(2026, 6, 16), cst(2026, 6, 20)),
    ("I'm in Denver July 3-10", cst(2026, 7, 3), cst(2026, 7, 11), "scheduled", cst(2026, 7, 3), cst(2026, 7, 11)),
    # another date than he said
    ("I'm in Denver until 20 June", None, cst(2026, 7, 20), "asked", None, None),
    ("I'm in Denver until Friday", None, cst(2026, 6, 30), "asked", None, None),
    ("I'm in Denver from 18 June to 20 June", cst(2026, 6, 20), cst(2026, 6, 21), "asked", None, None),
    ("I'm in Denver from 18 June to 20 June", cst(2026, 6, 16), cst(2026, 6, 18), "asked", None, None),
    # no date in his words: the end is asked for, a start or end that would change what is true now as well
    ("I'm in Denver", None, cst(2026, 6, 20), "asked", None, None),
    ("I'm in Denver", None, cst(2026, 6, 1), "asked", None, None),
]  # fmt: skip


@pytest.mark.parametrize(("body", "start", "end", "result", "from_", "to"), DATES)
async def test_dates_come_from_his_words(w, body, start, end, result, from_, to):
    mid = await w.say("ayman", body)
    out = await w.remember(
        ALICE, value="Denver", quote=body, message_id=mid, valid_from=start, valid_to=end, cfg=LOCAL, **AWAY
    )  # fmt: skip
    assert out.result == result, out.why
    kept = [(f["valid_from"], f["valid_to"]) for f in await w.rows("SELECT * FROM facts")]
    assert kept == ([] if result == "asked" else [(from_ and service.iso(from_), service.iso(to))])


async def test_a_date_he_did_not_say_is_dropped_only_when_that_changes_nothing_now(w):
    body = "Blue Kite is on hold until I say so"
    kw = dict(value="paused", cfg=LOCAL)
    out = await w.his(body, valid_from=day(-20), valid_to=day(30), **kw)
    assert out.result == "saved" and "date" in out.why
    (f,) = await w.rows("SELECT * FROM facts")
    assert (f["valid_from"], f["valid_to"]) == (None, None)
    # "is over" is about now, whatever start date comes with it
    out = await w.his("Blue Kite is over", day(1), valid_from=day(30), now=day(1), cfg=LOCAL)
    assert out.result == "asked" and await w.value() == "paused"
    d = await digest.build(w.db, day(1), CHICAGO)
    assert d and "Blue Kite is ended from 15 Jul 2026?" in d.text


async def test_a_move_that_lies_ahead_is_never_todays_home(w):
    await w.remember(AYMAN, value="Shelbyville", now=day(-1), **HOME)
    body = "I'm moving to Springfield in August"
    mid = await w.say("ayman", body)
    kw = {**HOME, "value": "Springfield", "quote": body, "message_id": mid, "cfg": LOCAL}
    assert (await w.remember(ALICE, **kw)).result == "refused"
    for wrong in (day(-1), cst(2026, 9, 1)):
        assert (await w.remember(ALICE, valid_from=wrong, **kw)).result in ("refused", "asked")
    assert await w.value("home", "ayman") == "Shelbyville"
    assert (await w.remember(ALICE, valid_from=cst(2026, 8, 1), **kw)).result == "scheduled"
    body = "I live in Springfield starting August 1"
    mid = await w.say("ayman", body)
    out = await w.remember(ALICE, **{**kw, "quote": body, "message_id": mid})
    assert out.result == "refused" and "later" in out.why


# ---- questions, taking back, forgetting
async def test_yes_to_a_check_question_renews_a_fact_that_a_system_owns(w):
    """His word ranks below the system's here, so "confirm" alone renewed nothing and he was asked for ever."""
    await w.speakers("alice")
    kw = dict(subject="ayman", attribute="gate", kind=Kind.OBSERVED)
    await w.remember(ALICE, value="B4", origin="system", **kw)
    await nightly.run(w.db, day(91), CHICAGO)
    (q,) = await w.rows("SELECT id FROM fact_questions")
    await service.answer(w.db, AYMAN, q["id"], "yes", day(92))
    n = await nightly.run(w.db, day(93), CHICAGO)
    assert (n.unconfirmed, n.questions) == (0, 0)
    assert (await service.current(w.db, day(93)))[0]["unconfirmed_since"] is None


async def test_undo_goes_back_one_step_at_a_time_and_only_the_last(w):
    await w.remember(AYMAN, value="paused")
    await w.remember(AYMAN, value="paused", valid_to=day(40), now=day(1))
    first, second = [c["id"] for c in await w.rows("SELECT id FROM fact_changes ORDER BY rowid")]
    with NO:  # the same row, but its end date came later
        await service.undo(w.db, AYMAN, first, day(2))
    await service.undo(w.db, AYMAN, second, day(2))
    await service.undo(w.db, AYMAN, first, day(2))
    assert await w.value() is None
    # an end he can take back even after something newer was said and undone
    await w.remember(AYMAN, value="live", now=day(3))
    await nightly.run(w.db, day(100), CHICAGO)
    (q,) = await w.rows("SELECT id FROM fact_questions WHERE closed_at IS NULL")
    await service.answer(w.db, AYMAN, q["id"], "no", day(100))
    (ended,) = await w.rows("SELECT id FROM fact_changes WHERE after IS NULL AND undone_at IS NULL")
    await w.remember(AYMAN, value="paused", now=day(101))
    (newest,) = await w.rows("SELECT id FROM fact_changes ORDER BY rowid DESC LIMIT 1")
    with NO:
        await service.undo(w.db, AYMAN, ended["id"], day(102))
    await service.undo(w.db, AYMAN, newest["id"], day(102))
    await service.undo(w.db, AYMAN, ended["id"], day(102))
    assert await w.value() == "live"


async def test_a_secret_cannot_hide_in_the_attribute(w):
    before = await w.dump()
    for attribute, value in (
        ("card_4111111111111111", "x"), ("ssn_123456789", "x"), ("ssn", "123456789"), ("wifi_password", "hunter22"),
    ):  # fmt: skip
        assert (await w.remember(AYMAN, attribute=attribute, value=value)).result == "refused"
    assert await w.dump() == before


MARK = "Zebra Quill"


async def everything(w) -> str:
    out = await w.dump()
    for table in ("hub_state", "audit_log"):
        out += json.dumps(await w.rows(f"SELECT * FROM {table}"))
    return out.casefold()


async def test_a_forgotten_name_is_in_no_table(w):
    await service.add_subject(w.db, AYMAN, MARK, "venture", ["ZUL9"], NOW)
    await service.add_subject(w.db, AYMAN, "Harbor Cafe", "venture", ["the Zebra Quill cafe"], NOW)
    await w.speakers("alice")
    await watch.sweep(w.db, NOW, ON)
    await w.remember(AYMAN, MARK, "live")
    await w.remember(AYMAN, MARK, "ended", now=day(1))
    await w.remember(AYMAN, MARK, "paused", valid_from=day(30), now=day(1))
    await w.remember(ALICE, MARK, "live", now=day(1))
    await w.remember(ALICE, MARK, "ended", origin="his_words", quote="zebra-quill is over")
    await w.remember(ALICE, "ayman", "founder", attribute="zebra_quill_role", origin="note")
    await w.remember(AYMAN, "ayman", "I run ZebraQuill", attribute="work")
    await w.remember(AYMAN, "Zebra Quil", "live")
    await w.remember(BOB, "Harbor Cafe", "x", attribute="note", quote="next to ZUL9", origin="outside")  # fmt: skip
    last = (await w.rows("SELECT id FROM fact_changes ORDER BY rowid DESC LIMIT 1"))[0]["id"]
    await service.undo(w.db, AYMAN, last, day(2))
    await nightly.run(w.db, day(3), CHICAGO)
    assert "zebra" in await everything(w)
    await w.say("ayman", "Harbor Cafe is live. Harbor Cafe is live, Zebra Quill was a mistake", day(3))  # fmt: skip
    await service.forget(w.db, AYMAN, MARK, day(4))
    # he wrote this before he said forget, and the sweep reads it only now
    await watch.sweep(w.db, day(4), ON)
    await nightly.run(w.db, day(5), CHICAGO)
    left = await everything(w)
    for name in ("zebra", "quill", "zul9"):
        assert name not in left, name


async def test_only_he_brings_a_forgotten_name_back(w):
    await service.forget(w.db, AYMAN, "Blue Kite", NOW)
    with NO:
        await service.add_subject(w.db, ctx("bob", "admin"), "Blue Kite", "venture", [], day(1))
    with NO:
        await service.add_subject(w.db, ctx("bob", "admin"), "Red Lantern", "venture", ["BK"], day(1))  # fmt: skip
    assert len(await w.rows("SELECT * FROM fact_forgotten")) == 2
    await service.add_subject(w.db, AYMAN, "Blue Kite", "venture", [], day(1))
    long = "the first small shop of Sam and Kim by the old harbor"
    await service.forget(w.db, AYMAN, long, day(1))
    out = await w.remember(ALICE, "Harbor Cafe", "x", attribute="note", quote=f"it was {long} once")
    assert out.result == "ignored"


# ---- the card with an agent's first reply
async def test_a_session_gets_the_card_only_when_facts_are_on(w):
    await w.remember(AYMAN, value="live")
    for mode in ("off", "shadow", "nonsense"):
        assert await attach.for_session(w.db, "s1", mode, NOW) is None
    assert await w.rows("SELECT * FROM fact_card_sent") == []
    first = await attach.for_session(w.db, "s1", "on", NOW)
    assert first and "LIVE: Blue Kite" in first
    assert await attach.for_session(w.db, "s1", "on", day(1)) is None
    assert await attach.for_session(w.db, "s2", "on", day(1)) == first
    await w.remember(AYMAN, now=day(2))
    again = await attach.for_session(w.db, "s1", "on", day(2))
    assert again and "ENDED: Blue Kite" in again


async def test_a_trip_that_ended_since_the_card_was_built_is_not_on_it(w):
    await w.remember(AYMAN, value="Denver", valid_to=day(1), **AWAY)
    await watch.sweep(w.db, day(1.1), ON)
    text = await attach.for_session(w.db, "s1", "on", day(1.1))
    assert text and "TRAVEL: none recorded" in text


async def test_time_is_applied_also_when_he_says_nothing_and_a_fault_in_it_does_not_stop_the_reading(
    w, monkeypatch
):
    await w.remember(AYMAN, value="Denver", valid_to=day(1), **AWAY)
    await w.remember(AYMAN, value="paused", valid_from=day(2))
    await watch.sweep(w.db, day(0), ON)  # the first run only sets the cursor
    await watch.sweep(w.db, day(3), ON)
    assert await w.value() == "paused"
    assert [f["value"] for f in await service.current(w.db, day(3))] == ["paused"]

    async def broken(*_: object) -> None:
        raise RuntimeError("no")

    monkeypatch.setattr(service, "settle", broken)
    await w.say("ayman", "Blue Kite is live", day(3))
    assert await watch.sweep(w.db, day(3.1), ON) == {"saved": 1}


# ---- many at once, and a year of anything
async def test_twenty_at_once_leave_one_current_row_and_one_question(w):
    await w.speakers("alice")
    his = [
        (v, await w.say("ayman", f"Blue Kite is {v}", day(-i)))
        for i, v in enumerate(("live", "paused", "ended"))
    ]
    calls = [
        w.remember(ALICE, value=v, quote=f"Blue Kite is {v}", message_id=mid) for v, mid in his * 5
    ]
    calls += [w.remember(BOB, origin="his_words", quote="Blue Kite is over") for _ in range(5)]
    outs = await asyncio.gather(*calls)
    assert await w.value() == "live"
    assert len({o.question_id for o in outs if o.question_id}) == 1
    assert len(await w.rows("SELECT * FROM fact_changes")) <= 3


async def test_nightly_twice_on_the_days_the_clocks_change_and_after_a_week_off(w):
    await w.remember(AYMAN, value="Springfield", now=local(2026, 2, 1), **HOME)
    ends = local(2026, 3, 9)  # the end of 8 March, the day with 23 hours
    await w.remember(AYMAN, value="Denver", valid_to=ends, now=local(2026, 3, 1), **AWAY)
    await w.remember(AYMAN, value="paused", now=local(2026, 3, 1), valid_from=local(2026, 11, 1, 1, 30))  # fmt: skip
    for at, travel, paused in (
        (local(2026, 3, 8, 3), True, False),
        (local(2026, 3, 9, 3), False, False),
        (local(2026, 11, 1, 3), False, True),
        (local(2026, 11, 8, 3), False, True),
    ):
        await nightly.run(w.db, at, CHICAGO)
        before = await w.dump()
        n = await nightly.run(w.db, at, CHICAGO)
        assert await w.dump() == before
        assert not any(v for k, v in vars(n).items() if k != "card_chars")
        text = await stored(w)
        assert ("Denver until 8 Mar 2026" in text, "PAUSED: Blue Kite (since 1 Nov 2026)" in text) == (travel, paused)  # fmt: skip


@pytest.mark.parametrize("seed", range(3))
async def test_a_year_of_random_operations(w, seed):
    rng, at = random.Random(seed), NOW
    await service.set_speakers(w.db, AYMAN, ["alice"], NOW, "America/Chicago")
    values = {"status": ["live", "paused", "ended"], "home": ["Springfield", "Shelbyville"],
              "location": ["Denver", "Ogdenville"], "rent": ["900", "950"]}  # fmt: skip
    tz = "America/Chicago"
    say = {"status": "{s} is {v}", "home": "I moved to {v}", "location": "I'm in {v}", "rent": "{s} rent is {v}"}  # fmt: skip
    category = {"home": Category.HOME, "location": Category.TEMPORARY, "rent": Category.MONEY}
    done: list[str] = []
    for _ in range(400):
        at += timedelta(hours=rng.randrange(1, 44))
        act = rng.random()
        try:
            if act < 0.65:
                attribute = rng.choice(list(values))
                subject = "ayman" if attribute in ("home", "location") else rng.choice(["Blue Kite", "BK", "Harbor Cafe"])  # fmt: skip
                v = rng.choice(values[attribute])
                body = say[attribute].format(s=subject, v=v)
                start = at + timedelta(days=rng.randrange(-20, 60)) if rng.random() < 0.3 else None
                end = (start or at) + timedelta(days=rng.randrange(1, 90)) if rng.random() < 0.5 else None  # fmt: skip
                kw = dict(attribute=attribute, category=category.get(attribute, Category.OTHER), valid_from=start,
                          valid_to=end, quote=body, now=at, cfg=LOCAL)  # fmt: skip
                who = rng.choice([AYMAN, AYMAN, ALICE, BOB])
                if who is ALICE and rng.random() < 0.6:
                    kw["message_id"] = await w.say("ayman", body, at - timedelta(days=rng.randrange(40)))  # fmt: skip
                kw["origin"] = rng.choice(service.ORIGINS)
                done.append((await w.remember(who, subject, v, **kw)).result)
            elif act < 0.75:
                for q in (await service.questions(w.db, AYMAN))[:2]:
                    reply = rng.choice(["yes", "no", (at + timedelta(days=9)).date().isoformat()])
                    done.append((await service.answer(w.db, AYMAN, q["id"], reply, at, tz)).result)
            elif act < 0.85:
                rows = await w.rows("SELECT id FROM fact_changes ORDER BY rowid DESC LIMIT 2")
                if rows:
                    await service.undo(w.db, AYMAN, rng.choice(rows)["id"], at, tz)
                    done.append("undo")
            elif act < 0.97:
                before = await nightly.run(w.db, at, CHICAGO)
                assert before.card_chars <= card.MAX_CHARS and not before.too_long
                done.append("nightly")
            elif act < 0.98:
                await service.forget(w.db, AYMAN, rng.choice(["Harbor Cafe", "Ogdenville"]), at, tz)
                done.append("forget")
            else:
                await service.add_subject(w.db, AYMAN, "Harbor Cafe", "venture", [], at, tz)
        except HubError:
            done.append("error")
        await _holds(w, at)
    assert {"saved", "confirmed", "scheduled", "history", "asked", "claim", "undo", "nightly"} <= set(done)  # fmt: skip


async def _holds(w, at) -> None:
    double = "SELECT 1 FROM facts WHERE state='current' GROUP BY subject_id, attribute HAVING COUNT(*) > 1"  # fmt: skip
    assert await w.rows(double) == []
    now = service.iso(at)
    true = {(f["value"], f["said_at"]) for f in await w.rows(SHOWN_FACT) if not (f["valid_to"] and f["valid_to"] <= now)}  # fmt: skip
    shown = await service.current(w.db, at)
    assert {(f["value"], f["said_at"]) for f in shown} == true
    assert all(not f["until"] or f["until"] > now for f in shown)
    for name in ("ayman", "bk", "Harbor Cafe"):
        view = await service.subject_view(w.db, name, at)
        assert view is None or ("PAST" not in view["text"] and len(view["text"]) <= 1500)
        full = await service.subject_view(w.db, name, at, history=True)
        assert full is None or len(full["text"]) <= 1500
    built = await card.build(w.db, at, CHICAGO)
    assert len(built.text) <= card.MAX_CHARS
    # what waits with a session is what is true: nothing changed since without a new card
    await service.settle(w.db, at, "America/Chicago")
    rows = await w.rows("SELECT hash FROM fact_cards")
    ripe = (
        "unconfirmed since" in built.text
    )  # a date passes on the card by itself; the nightly run stores that
    assert rows and (ripe or rows[0]["hash"] == (await card.build(w.db, at, CHICAGO)).hash)


# ---- secrets, and names that only look forgotten
@pytest.mark.parametrize(
    "text",
    [
        "4111.1111.1111.1111",
        "4 1 1 1 1 1 1 1 1 1 1 1 1 1 1 1",
        "4111 1111\n1111 1111",
        "３７８２ ８２２４６３ １０００５",
        "his social is 123-45-6789",
        "password is hunter22",
        "the password: hunter22 for the shop",
        "the pin is 4821",
        "passport number X1234567",
        "routing 021000021 account 123456789",
        "the code is 482913",
        "ghp_" + "a1B2" * 9,
    ],
)
async def test_more_secrets_are_refused(w, text):
    for kw in ({"value": text}, {"value": "x", "quote": text}):
        assert (await w.remember(AYMAN, attribute="note", **kw)).result == "refused"
    await watch.sweep(w.db, NOW, ON)
    await w.say("ayman", f"Blue Kite is over, {text}")
    await watch.sweep(w.db, NOW, ON)
    assert await w.rows("SELECT * FROM facts") == []


@pytest.mark.parametrize(
    "text",
    [
        "no password on the wifi at the shop",
        "pin the menu to the door",
        "the code of conduct",
        "account manager",
    ],
)
async def test_talk_about_secrets_is_no_secret(w, text):
    assert (await w.remember(AYMAN, attribute="note", value=text)).result == "saved"


async def test_forgetting_a_name_leaves_another_subject_that_holds_it_and_says_so(w):
    await service.add_subject(w.db, AYMAN, "Blue Kite Two", "venture", [], NOW)
    counts = await service.forget(w.db, AYMAN, "Blue Kite", NOW)
    assert counts["names_left"] == 1 and counts["subjects"] == 1
    assert [s["name"] for s in await service.find(w.db, "Blue Kite Two", NOW)] == ["Blue Kite Two"]
