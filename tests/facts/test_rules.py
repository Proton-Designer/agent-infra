"""Fact rules: the whole rank table, every step in order, and the 26 cases of the design review (names made up)."""

from __future__ import annotations

import itertools
from datetime import UTC, datetime, timedelta

import pytest

from hub.facts.rules import (
    CHECK_DAYS,
    RANK,
    Action,
    Category,
    Kind,
    Mode,
    Source,
    Statement,
    check_by,
    decide,
)  # fmt: skip

DAY0 = datetime(2026, 1, 1, tzinfo=UTC)
NOW = DAY0 + timedelta(days=365)


def day(n: int) -> datetime:
    return DAY0 + timedelta(days=n)


def st(value: str = "a", said: int = 300, **kw) -> Statement:
    base = dict(kind=Kind.DECLARED, source=Source.OWNER, value=value, said_at=day(said))
    return Statement(**{**base, **kw})


# ---- who may set what: the table of the design, row by row, written out again on purpose
TABLE = {
    Kind.DECLARED: (3, 3, 1, 1, 1, 0, 0),
    Kind.OBSERVED: (2, 1, 3, 2, 1, 0, 0),
    Kind.AGREED: (2, 1, 2, 3, 1, 0, 0),
}
ORDER = (
    Source.OWNER, Source.RELAY, Source.SYSTEM, Source.SIGNED, Source.NOTE, Source.GUESS,
    Source.OUTSIDER,
)  # fmt: skip


def test_the_rank_table_is_the_design():
    assert {k: tuple(RANK[k][s] for s in ORDER) for k in Kind} == TABLE
    assert set(ORDER) == set(Source)


# ---- the steps, first match wins
@pytest.mark.parametrize("mode", [Mode.ASKS, Mode.SUPPOSES])
def test_step_1_a_question_or_a_what_if_is_ignored(mode):
    assert decide(st("ended"), st("active", 310, mode=mode), NOW).action is Action.IGNORE


def test_step_2_an_unknown_name_is_asked_about():
    assert decide(None, st(subject_known=False), NOW).action is Action.ASK


@pytest.mark.parametrize("kind", list(Kind))
@pytest.mark.parametrize("source", [Source.GUESS, Source.OUTSIDER])
@pytest.mark.parametrize("known", [True, False])
def test_step_3_a_guess_or_a_stranger_leaves_a_claim_and_never_a_question(kind, source, known):
    new = st("active", 364, kind=kind, source=source, subject_known=known)
    for current in (None, st("ended")):
        assert decide(current, new, NOW).action is Action.CLAIM


PROTECTED = [Category.PERMISSION, Category.ROUTING, Category.MONEY, Category.IDENTITY]


@pytest.mark.parametrize("category", PROTECTED)
def test_step_4_an_agent_cannot_relay_a_sensitive_fact(category):
    new = st("yes", 364, source=Source.RELAY, category=category)
    assert decide(None, new, NOW).action is Action.ASK
    assert decide(st("no", category=category), new, NOW).action is Action.ASK
    # he can
    assert decide(None, st("yes", 364, category=category), NOW).action is Action.SET


@pytest.mark.parametrize("ended", ["ended", "Ended", " ENDED "])
def test_step_4_an_agent_cannot_relay_the_end_of_a_venture(ended):
    new = st(ended, 364, source=Source.RELAY, category=Category.VENTURE)
    assert decide(st("active", category=Category.VENTURE), new, NOW).action is Action.ASK
    paused = st("paused", 364, source=Source.RELAY, category=Category.VENTURE)
    assert decide(st("active", category=Category.VENTURE), paused, NOW).action is Action.SET


def test_step_4_a_relay_of_what_is_already_recorded_asks_nothing_and_renews_nothing():
    current = st("ended", category=Category.VENTURE)
    new = st("ended", 364, source=Source.RELAY, category=Category.VENTURE)
    assert decide(current, new, NOW).action is Action.IGNORE


def test_a_temporary_fact_needs_an_end():
    assert decide(None, st("away", category=Category.TEMPORARY), NOW).action is Action.ASK
    ok = st("away", 364, category=Category.TEMPORARY, valid_to=day(370))
    assert decide(None, ok, NOW).action is Action.SET


def test_step_5_the_same_value_confirms():
    d = decide(st("Active  now"), st("active now", 364), NOW)
    assert d.action is Action.CONFIRM and d.ends is None


def test_step_5_the_same_value_with_an_end_date_gives_the_fact_that_end():
    assert decide(st(), st(said=364, valid_to=day(400)), NOW).ends == day(400)
    # already over: the current fact ends too, it is not kept alive by the confirmation
    assert decide(st(), st(said=364, valid_to=day(364)), NOW).ends == day(364)
    # nobody less entitled can end it, and neither can an older remark
    less = st(said=364, source=Source.NOTE, valid_to=day(400))
    assert decide(st(), less, NOW).ends is None
    assert decide(st(), st(said=200, valid_to=day(400)), NOW).ends is None


def test_step_6_what_is_over_goes_to_history():
    assert decide(st("b"), st("a", 364, valid_to=day(364)), NOW).action is Action.HISTORY
    assert decide(None, st("a", 364, valid_to=NOW), NOW).action is Action.HISTORY  # ends now = over


def test_step_7_what_starts_later_is_scheduled():
    assert decide(st("b"), st("a", 364, valid_from=day(400)), NOW).action is Action.SCHEDULE
    assert decide(st("b"), st("a", 364, valid_from=NOW), NOW).action is Action.SET


def test_step_8_nothing_current_or_a_current_fact_that_ended():
    assert decide(None, st(), NOW).action is Action.SET
    assert decide(st("b", valid_to=day(364)), st("a", 200), NOW).action is Action.SET


def test_steps_9_to_11_every_pair_of_sources_in_both_orders():
    """The whole outcome table for two different values, worked out from the design's own words."""
    for kind, old, new in itertools.product(Kind, ORDER, ORDER):
        r_old, r_new = TABLE[kind][ORDER.index(old)], TABLE[kind][ORDER.index(new)]
        if not r_old or not r_new:
            continue  # a source of rank 0 never holds the current fact, and step 3 covers the new one
        for newer in (True, False):
            current = st("a", 300, kind=kind, source=old)
            statement = st("b", 301 if newer else 299, kind=kind, source=new)
            if newer and r_new >= r_old:
                want = Action.SET
            elif not newer and r_new <= r_old:
                want = Action.HISTORY
            else:
                want = Action.RECHECK if kind is Kind.OBSERVED else Action.ASK
            assert decide(current, statement, NOW).action is want, (kind, old, new, newer)


def test_an_old_chat_imported_late_never_wins():
    """Whatever order two of his own statements arrive in, the one he SAID last is current."""
    a, b = st("active", 100), st("ended", 200)
    assert decide(a, b, NOW).action is Action.SET
    assert decide(b, a, NOW).action is Action.HISTORY


def test_two_statements_of_the_same_moment_keep_the_first():
    assert decide(st("a"), st("b"), NOW).action is Action.HISTORY


def test_dates_need_a_zone_and_an_order():
    with pytest.raises(ValueError, match="time zone"):
        st(valid_to=datetime(2026, 1, 1))  # noqa: DTZ001
    with pytest.raises(ValueError, match="before it starts"):
        st(valid_from=day(10), valid_to=day(9))


def test_check_dates():
    days = {
        Category.PRIORITY: 60, Category.VENTURE: 90, Category.JOB: 90, Category.HOME: 180,
        Category.ROLE: 180,
    }  # fmt: skip
    for category, n in days.items():
        assert check_by(category, day(0)) == day(n)
    assert check_by(Category.PREFERENCE, day(0)) is None
    assert check_by(Category.TEMPORARY, day(0)) is None
    assert set(CHECK_DAYS) == set(Category)


# ---- the 26 cases of the design review
D, OBS, G = Kind.DECLARED, Kind.OBSERVED, Kind.AGREED
YOU, REL, SYS, PAPER, NOTE, AGENT, MAIL = ORDER
V, PERM, PREF = Category.VENTURE, Category.PERMISSION, Category.PREFERENCE


def f(kind, value, source, said, category=Category.OTHER, **kw):
    return st(value, said, kind=kind, source=source, category=category, **kw)


CASES = [
    ("a venture ended, nothing stored", None, f(D, "ended", YOU, 361, V), 362, Action.SET),
    ("an old plan says active, he says stopped", f(D, "active", NOTE, 250), f(D, "ended", YOU, 361, V), 362, Action.SET),
    ("an agent insists it is live", f(D, "ended", YOU, 361), f(D, "active", AGENT, 363), 363, Action.CLAIM),
    ("a vendor mail says the plan renews", f(D, "ended", YOU, 361), f(D, "active", MAIL, 364), 364, Action.CLAIM),
    ("an old chat imported late", f(D, "ended", YOU, 361), f(D, "active", YOU, 240), 365, Action.HISTORY),
    ("he said Friday, the airline moves it", f(OBS, "fri", YOU, 354), f(OBS, "sat", SYS, 358), 358, Action.SET),
    ("he said submitted, the system says missing", f(OBS, "submitted", YOU, 336), f(OBS, "missing", SYS, 337), 337, Action.SET),
    ("he says it ran, the record says not", f(OBS, "not run", SYS, 360), f(OBS, "ran", YOU, 361), 361, Action.RECHECK),
    ("he only asks", f(OBS, "not run", SYS, 360), f(OBS, "ran", YOU, 361, mode=Mode.ASKS), 361, Action.IGNORE),
    ("he says a call moved, the calendar does not yet", f(OBS, "3pm", SYS, 355), f(OBS, "4pm", YOU, 356), 356, Action.RECHECK),
    ("then the calendar moves it", f(OBS, "4pm", YOU, 356), f(OBS, "5pm", SYS, 357), 357, Action.SET),
    ("a signed offer against his older word", f(D, "X", YOU, 220), f(D, "Y", PAPER, 375), 375, Action.ASK),
    ("a start date in a signed letter", f(G, "feb 1", YOU, 370), f(G, "jan 15", PAPER, 375), 375, Action.SET),
    ("a job starts next month", f(D, "student", YOU, 300), f(D, "job", YOU, 376, valid_from=day(400)), 376, Action.SCHEDULE),
    ("a lease names a new city", f(D, "city A", YOU, 200), f(D, "city B", PAPER, 380), 380, Action.ASK),
    ("a trip is over, home is restated", f(D, "trip", YOU, 360, valid_to=day(369)), f(D, "home", YOU, 300), 372, Action.SET),
    ("an agent relays a preference", None, f(D, "60s", REL, 362, PREF), 362, Action.SET),
    ("an agent relays a changed preference", f(D, "5 min", YOU, 350), f(D, "1 min", REL, 362, PREF), 362, Action.SET),
    ("an agent relays a go-ahead", f(D, "no go", YOU, 361), f(D, "go", REL, 362, PERM), 362, Action.ASK),
    ("two agents disagree", f(OBS, "ended", AGENT, 332), f(OBS, "active", AGENT, 353), 362, Action.CLAIM),
    ("the hub's own table settles it", f(OBS, "active", AGENT, 353), f(OBS, "archived", SYS, 362), 362, Action.SET),
    ("he paused it, an agent reports progress", f(D, "paused", YOU, 362), f(D, "active", AGENT, 363), 363, Action.CLAIM),
    ("he restarts a venture", f(D, "ended", YOU, 361), f(D, "active", YOU, 400, V), 400, Action.SET),
    ("a dictated name matches nothing", None, f(D, "evaluating", YOU, 358, subject_known=False), 358, Action.ASK),
    ("he muses about restarting it", f(D, "ended", YOU, 361), f(D, "active", YOU, 370, mode=Mode.SUPPOSES), 370, Action.IGNORE),
    ("two of his notes disagree, the later one wins", f(D, "oct", NOTE, 321), f(D, "jun", NOTE, 322), 362, Action.SET),
]  # fmt: skip


@pytest.mark.parametrize(
    "current, new, today, want", [c[1:] for c in CASES], ids=[c[0] for c in CASES]
)
def test_design_case(current, new, today, want):
    assert decide(current, new, day(today)).action is want


def test_all_26_cases_are_here():
    assert len(CASES) == 26
