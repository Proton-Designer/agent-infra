"""Item 20: facts switched on do not touch the Brain, and no check sees a note that is merely old or a project with no note."""

from __future__ import annotations

import datetime as dt
import re
from pathlib import Path

from brain import detectors
from hub.facts import card
from tests.facts.world import AYMAN, NOW, day

NOW_G = dt.datetime(2026, 12, 29, tzinfo=dt.UTC)
OLD = "2026-11-25T00:00:00Z"
ROOT = Path(__file__).resolve().parents[2]


async def test_a_venture_that_ends_changes_the_facts_and_asks_for_no_note(w):
    before = (await w.rows("SELECT COUNT(*) AS n FROM messages WHERE sender_id='system'"))[0]["n"]
    out = await w.remember(AYMAN, value="ended", now=day(1))
    assert out.result and await w.value() == "ended"
    after = (await w.rows("SELECT COUNT(*) AS n FROM messages WHERE sender_id='system'"))[0]["n"]
    assert after == before
    text = await card.note_text(w.db, day(1))  # the note is written as text ...
    assert "Ayman now" in text
    callers = [p for d in ("hub",) for p in (ROOT / d).rglob("*.py")
               if re.search(r"(?<!def )\bnote_text\(", p.read_text()) and p.name != "card.py"]  # fmt: skip
    assert callers == []  # ... and nothing ever calls it


def _note(**kw):
    return {"title": "Some project", "type": "project", "domain": "business", "status": "active",
            "summary": "The status of the project", "modified_time": OLD, "volatility": "volatile", **kw}  # fmt: skip


def test_an_active_project_note_untouched_for_a_month_is_no_finding():
    notes = {"hub": _note(title="Business - Index", type="area"), "p": _note()}
    edges = [("hub", "LINKS_TO", "p", None), ("p", "PART_OF", "hub", None)]
    for later in (0, 180, 720):  # days
        now = NOW_G + dt.timedelta(days=later)
        found = [f for kind in detectors.ALL for f in detectors.CHECKS[kind](notes, edges, now)]
        assert found == [], later


def test_nothing_but_a_dead_link_can_say_that_a_project_has_no_note():
    """The checks only see the graph: what is on the hub (teams, ventures, goals) is no input to any of them."""
    src = (ROOT / "brain" / "detectors.py").read_text() + (ROOT / "brain" / "nightly.py").read_text()
    assert not re.search(r"\b(teams|goals|fact_subjects|ventures)\b", src)


def test_nobody_who_is_told_how_to_work_is_told_about_the_brain():
    charter = (ROOT / "hub_teams" / "charter.py").read_text()
    assert not re.search(r"\bBrain\b|librarian|search_notes|brain-inbox", charter)
    senders = [p for p in (ROOT / "hub").rglob("*.py") if "room-brain-inbox" in p.read_text()]
    assert senders == []  # no code path writes a note request


async def test_a_cloud_agent_gets_the_card_only_and_may_not_ask_about_a_project(w):
    """Sage, Duet, ChatGPT, Gemini, Perplexity are of the tiers public or external: they get the card, nothing about one subject or its history."""
    import pytest

    from hub.facts import api
    from hub.rooms.errors import HubError

    outsider = next(a for a in __import__("tests.hubtest", fromlist=["AGENTS"]).AGENTS if a.tier in ("public", "external"))
    from tests.facts.world import ctx

    with pytest.raises(HubError) as e:
        await api.about(w.db, ctx(outsider.id), None, False)
    assert e.value.status_code in (403, 404)
