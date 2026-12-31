"""NIGHT-2 (items 35, 9): a value a page shows is made from what is true now, not from a second count or an old record."""

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

from hub.console import agents, home_next_router, home_next_view, rules
from hub.console.home import needs_tip


def test_the_needs_you_sentence_follows_the_number_the_page_shows():
    bar = {"pills": [{"key": "needs", "value": "0", "warn": False, "tip": needs_tip(0)}]}
    home_next_router.say_count(bar, 1)
    pill = bar["pills"][0]
    assert (pill["value"], pill["warn"], bar["needs"]) == ("1", True, 1)
    assert pill["tip"].startswith("1 thing waiting on you")
    home_next_router.say_count(bar, 0)
    assert bar["pills"][0]["tip"] == "Nothing is waiting on you."


def test_a_ring_put_off_for_a_busy_agent_is_not_a_failed_wake():
    for error in ("pane_busy", "pane_compacting", "pane_person_typing", "too_soon"):
        assert agents._woke({"ok": 0, "error": error}), error
    assert not agents._woke({"ok": 0, "error": "unknown_session"})
    assert agents._woke({"ok": 1, "error": None})


def test_a_project_with_nothing_left_to_do_is_not_said_to_be_working():
    def word(done: int, total: int) -> str:
        p = SimpleNamespace(id="g1", state="open", owners=(SimpleNamespace(kind="agent"),), unclear=False, summary="", domain="",
                            name="Portal", due_at=None, tasks_done=done, tasks_total=total)  # fmt: skip
        with patch.object(home_next_view, "owner_menu", lambda *a, **k: ""):
            return home_next_view.project_row(
                p, cast(Any, SimpleNamespace(rows=[], zone=UTC, now=datetime.now(UTC)))
            )["state"]

    assert word(16, 16) == "All tasks done"
    assert word(101, 132) == word(0, 0) == "Working"


def test_a_rules_end_time_is_read_in_the_hubs_zone(monkeypatch):
    monkeypatch.setenv("HUB_WAKE_TIMEZONE", "Asia/Kolkata")
    at = rules.until_of("2027-01-01T09:30", datetime(2026, 12, 31, tzinfo=UTC))
    assert at and at.startswith("2027-01-01T04:00")
