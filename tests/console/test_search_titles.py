"""Item 25: every section title of the Settings pages can be found by the search. A new heading fails here until the search
knows it (hub/dashboard/static/os-search.js)."""

from __future__ import annotations

import re
from pathlib import Path

WEB = Path(__file__).resolve().parents[2] / "hub" / "dashboard"
PAGES = (
    "_board_home _board_owners _board_settings _board_trial _gates _alert_levels _blocker_mode _cloud security setup rules"
).split()


def test_every_section_title_of_settings_is_in_the_search() -> None:
    search = (WEB / "static" / "os-search.js").read_text().lower()
    titles = []
    for name in PAGES:
        text = (WEB / "templates" / "console" / f"{name}.html").read_text()
        titles += [t.strip() for t in re.findall(r"<h2[^>]*>([^<{]+)", text) if t.strip()]
    assert {
        "Who may speak for you",
        "What counts as important",
        "What agents know about you",
        "Gates",
    } <= set(titles)
    assert [t for t in titles if t.lower() not in search] == []
