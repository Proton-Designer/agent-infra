"""NIGHT-2 (items 35, 9): a value a page shows is made from what is true now, not from a second count or an old record."""

from hub.console import agents, home_next_router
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
