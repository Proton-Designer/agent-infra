"""What a sentence of his says: the statements the hub may save by itself, and (more of them) what it must leave alone.
Every name is made up. A wrong save is worse than a miss, so a doubtful sentence belongs in SILENT."""

from __future__ import annotations

import pytest

from hub.facts import words
from hub.facts.rules import Mode

ALIASES = {"Blue Kite": "bk", "BK": "bk", "Harbor Cafe": "hc", "Harbor Cafe Two": "hc2"}


def said(body: str) -> list[tuple[str, str]]:
    return [(sid, status) for sid, status, _ in words.statuses(body, ALIASES)]


CLEAR = [
    ("Blue Kite is over", "ended"),
    ("Blue Kite is officially over.", "ended"),
    ("we shut down blue-kite last month", "ended"),
    ("We shut Blue Kite down for good!", "ended"),
    ("I'm no longer working on Blue Kite", "ended"),
    ("I’m not doing Blue Kite anymore", "ended"),
    ("im done with BK", "ended"),
    ("FYI, Blue Kite's dead", "ended"),
    ("Update: Blue Kite was shut down in March", "ended"),
    ("Blue Kite is over because we lost the lease", "ended"),
    ("pause Blue Kite until I say so", "paused"),
    ("Blue Kite is on hold", "paused"),
    ("Put BlueKite on hold for now", "paused"),
    ("We paused the Blue Kite", "paused"),
    ("Blue Kite is live again", "live"),
    ("We restarted Blue Kite today", "live"),
    ("ok so Blue Kite is back on", "live"),
]


@pytest.mark.parametrize(("body", "status"), CLEAR)
def test_a_clear_statement_is_heard(body, status):
    assert said(body) == [("bk", status)]


SILENT = [
    "Is Blue Kite over?",
    "is Blue Kite over",
    "Blue Kite is over?",
    "why is Blue Kite on hold",
    "what if Blue Kite is over",
    "If Blue Kite is over, tell the landlord",
    "If sales drop, Blue Kite is over",
    "Once the lease ends, Blue Kite is over",
    "maybe Blue Kite is over",
    "I'm thinking about shutting down Blue Kite",
    "I want to pause Blue Kite",
    "We should pause Blue Kite",
    "I think Blue Kite is over",
    "I doubt Blue Kite is over",
    "Blue Kite has not ended",
    "Blue Kite isn't over",
    "Blue Kite is hardly over",
    "don't pause Blue Kite",
    "we never stopped Blue Kite",
    "Sam keeps saying Blue Kite is live",
    "Sam wrote: Blue Kite is over",
    "the mail says Blue Kite is over",
    "According to Sam, Blue Kite is over",
    "apparently Blue Kite is over",
    'The sign reads "Blue Kite is over"',
    '"Blue Kite is over"',
    "> Blue Kite is over",
    "```\nBlue Kite is over\n```",
    "run `Blue Kite is over`",
    "From: sam@example.com\nSubject: news\n\nBlue Kite is over",
    "On Monday at 9 Sam wrote:\nBlue Kite is over",
    "the meeting is over",
    "the Blue Kite meeting is over",
    "Blue Kite's lease is over",
    "Blue Kites are over",
    "Blue Kiteboard is over",
    "Blue Kite is over budget",
    "Blue Kite is running late",
    "Blue Kite closed a big deal",
    "Blue Kite is closed on Sundays",
    "Blue Kite is closed today",
    "I stopped by Blue Kite",
    "I'm done with Blue Kite for today",
    "I'm not working on Blue Kite today",
    "Blue Kite was live last year",
    "Blue Kite will be over in March",
    "Blue Kite is over tomorrow",
    "Blue Kite Harbor Cafe is over",
    "Blue Kite is paused over the summer, or live",
    "Blue Kite is live or paused",
    "Blue Kite is over. Just kidding",
    "Blue Kite is paused. Actually it's over.",
    "Blue Kite is paused. No, Blue Kite is over.",
    "Slogans:\n- Blue Kite is over\n- Harbor Cafe is live",
    "tell Sam Blue Kite is over",
    "write a post saying Blue Kite is over",
    "restart Blue Kite",
]


@pytest.mark.parametrize("body", SILENT)
def test_anything_doubtful_saves_nothing(body):
    assert said(body) == []


# A second reader's sentences: jokes, texts he works on, other people's news, "over" and "done" in other senses, dictation
# without full stops, two subjects in one breath. Each of these was saved, or came close to it.
TRICKY = [
    "yeah right, Blue Kite is over",
    "Haha, Blue Kite is dead",
    "Blue Kite is over 😂",
    "Blue Kite is over (kidding)",
    "In your dreams, Blue Kite is over",
    "Blue Kite is over, said no one ever",
    "Blue Kite is over, not",
    "Blue Kite is over. Not!",
    "Blue Kite is over. Nah.",
    "Blue Kite is over. That is a lie.",
    "Blue Kite is over. Or so they say.",
    "There is no way, Blue Kite is over",
    "I refuse to believe it, Blue Kite is over",
    "To be clear, nobody decided that Blue Kite is over",
    "I dreamt it, we shut down Blue Kite",
    "Sam asked, Blue Kite is over",
    "Heard from Sam, Blue Kite is over",
    "Blue Kite is over. That's what Sam said.",
    "Blue Kite is over\n- Sam",
    "Blue Kite is over - Sam",
    "Sam, 10:02\nBlue Kite is over",
    "What Sam wrote me today\nBlue Kite is over",
    "Sam called. Blue Kite is over.",
    "Sam's note:\nBlue Kite is over",
    "Subject line, Blue Kite is over",
    "Fix the grammar. Blue Kite is over.",
    "translate this\nBlue Kite is over",
    "Draft an email. We shut down Blue Kite. Thanks for everything.",
    "Can you post this? We shut down Blue Kite.",
    "Email Sam that, sadly, we shut down Blue Kite",
    "Tell them, Blue Kite is over",
    "Dear Sam, we shut down Blue Kite. Best, Ayman",
    "New tagline idea. Blue Kite is over. Long live Blue Kite.",
    "Did you hear? Blue Kite is over.",
    "Blue Kite is over. Is that right?",
    "Blue Kite is over. Can you check if that's true",
    "Blue Kite is over; if the lease ends",
    "In June, Blue Kite is over",
    "Next year, we shut down Blue Kite",
    "Soon, Blue Kite is over",
    "As of July, Blue Kite is on hold",
    "Worst case, Blue Kite is over",
    "Plan B, we pause Blue Kite",
    "Option 1 - pause Blue Kite",
    "Choices:\n1. pause Blue Kite\n2. close Harbor Cafe",
    "Two scenarios. Blue Kite is over. Or we find money.",
    "Blue Kite is over 9000 followers",
    "Blue Kite is over the moon",
    "Blue Kite is over at Sam's place",
    "Blue Kite is all over the news",
    "Blue Kite is done",
    "Blue Kite is running",
    "Blue Kite is dead serious",
    "Blue Kite is live on stage today",
    "Blue Kite is live, the stream just started",
    "Blue Kite is paused, the video I mean",
    "Blue Kite ended up fine",
    "I dropped Blue Kite off at the vet",
    "I'm done with Blue Kite's logo",
    "quit Blue Kite",
    "don't run Blue Kite any longer",
    "pause Blue Kite ads",
    "Sam's venture, Blue Kite, is over",
    "their Blue Kite is over",
    "Sam shut down Blue Kite",
    "you paused Blue Kite",
    "Blue Kite shut down yesterday, it's back up",
    "Blue Kite is dead, long live Blue Kite",
    "Blue Kite is over and done and live again",
    "the server for it died and Blue Kite is dead",
    "Blue Kite and Harbor Cafe are over",
    "Blue Kite, Harbor Cafe is over",
    "Between Blue Kite and Harbor Cafe, Harbor Cafe is over",
    "blue kite is over budget we need to cut",
    "im done with bk harbor cafe is live",
    "blue kite is on hold no wait it's live",
    "blue kite is on hold is what sam said",
    "blue kite is over i think",
    "blue kite is over or is it",
    "blue kite is live so to speak",
]


@pytest.mark.parametrize("body", TRICKY)
def test_sixty_and_more_tricky_sentences_save_nothing(body):
    assert said(body) == []


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ("Blue Kite is over. Can you take down the site?", "ended"),
        ("yes, Blue Kite is over", "ended"),
        ("we met the landlord today, we shut down Blue Kite", "ended"),
        ("I'm done with BK, moving on", "ended"),
        ("The lease ends in June. Blue Kite is on hold.", "paused"),
        ("Blue Kite is on hold until Sam signs", "paused"),
        ("we resumed blue kite this week", "live"),
    ],
)
def test_and_a_plain_one_among_other_words_is_still_heard(body, status):
    assert said(body) == [("bk", status)]


def test_what_is_retracted_beside_the_quote_is_no_support():
    for body in ("Fix this text. I live in Springfield", "I live in Springfield. That's what Sam said", "I live in Springfield lol"):  # fmt: skip
        quote = "I live in Springfield"
        within = words.around(body, quote)
        assert words.supports(quote, "Springfield", [], within, body=body, attribute="home")


def test_a_message_of_a_thousand_short_sentences_is_read_quickly():
    import time

    body = "Ok. " * 8000
    start = time.perf_counter()
    assert words.around(body, "Blue Kite is over") is None
    assert words.supports("Ok", "ok", [], "Ok.", body=body)
    said(body + "Blue Kite is over")
    assert time.perf_counter() - start < 5


def test_clauses_speak_for_themselves():
    assert said("Blue Kite is paused, but Harbor Cafe is live") == [
        ("bk", "paused"),
        ("hc", "live"),
    ]
    assert said("Blue Kite is paused and Harbor Cafe is not over") == [("bk", "paused")]
    assert said("Updates:\n- Blue Kite is over\n- Harbor Cafe is live") == [("bk", "ended"), ("hc", "live")]  # fmt: skip


def test_a_longer_name_is_not_its_shorter_one():
    assert said("Harbor Cafe Two is over") == [("hc2", "ended")]
    assert words.statuses("Harbor Cafe Two is over", {"Harbor Cafe": "hc"}) == []


def test_a_name_with_a_joining_word_in_it():
    assert words.statuses("Salt and Pepper is over", {"Salt and Pepper": "sp"})[0][:2] == ("sp", "ended")  # fmt: skip


def test_a_letter_that_only_looks_the_same_does_not_break_the_reader():
    assert words.statuses("K\u0131te is over", {"Kite": "k"}) == []


def test_a_long_message_is_read_quickly():
    import time

    start = time.perf_counter()
    said("pause Blue Kite " + "until until a " * 1100 + "?x")
    said("Blue Kite is over " + "and " * 4000)
    assert time.perf_counter() - start < 2


@pytest.mark.parametrize(
    ("quote", "value", "names", "ok"),
    [
        ("Blue Kite is over", "ended", ["Blue Kite", "BK"], True),
        ("BK is on hold", "paused", ["Blue Kite", "BK"], True),
        ("Blue Kite is paused, but Harbor Cafe is live", "paused", ["Blue Kite"], True),
        ("Blue Kite is paused, but Harbor Cafe is live", "live", ["Blue Kite"], False),
        ("Harbor Cafe is over", "ended", ["Blue Kite"], False),
        ("Is Blue Kite over", "ended", ["Blue Kite"], False),
        ("the Blue Kite meeting is over", "ended", ["Blue Kite"], False),
        ("I moved to Springfield", "Springfield", [], True),
        ("I moved to Springfield", "Shelbyville", [], False),
        ("I don't live in Springfield", "Springfield", [], False),
        (
            "no calls before 9",
            "no calls before 9",
            [],
            False,
        ),  # whose rule? he has to say "me" or "my"
        ("no calls to me before 9", "no calls to me before 9", [], True),
        ("should I move to Springfield", "Springfield", [], False),
    ],
)
def test_a_quote_must_say_it(quote, value, names, ok):
    assert (words.supports(quote, value, names) is None) is ok


def test_a_quote_is_read_with_the_sentence_it_was_cut_from():
    body = "Hello. I doubt Blue Kite is over. Harbor Cafe is live."
    assert words.around(body, "Blue Kite is over") == "I doubt Blue Kite is over."
    assert (
        words.around(body, "over. Harbor Cafe") == "I doubt Blue Kite is over. Harbor Cafe is live."
    )
    assert words.around(body, "Blue Kite is live") is None
    assert words.around("> Blue Kite is over", "Blue Kite is over") is None
    within = words.around(body, "Blue Kite is over")
    assert words.supports("Blue Kite is over", "ended", ["Blue Kite"], within)
    assert words.supports("I moved to Springfield", "Springfield", [], "If all goes well I moved to Springfield")  # fmt: skip


def test_names_and_quotes_compare_as_whole_words():
    assert words.key("Home-Base 2") == "homebase2"
    assert words.names("the blue-kite's lease", "Blue Kite")
    assert not words.names("blue kites", "Blue Kite")
    assert not words.names("anything", "--")
    assert words.contains("I’m  DONE with it", "i'm done with")
    assert not words.contains("overall", "over")
    assert words.mode("Blue Kite is over") is Mode.STATES
