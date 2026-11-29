"""A search hit from a Brain that caps output carries no web_url: the console still links it by its Drive id."""

from __future__ import annotations

from brain.mcp import budget
from hub.console.brain import shape_search


def test_capped_search_hits_still_get_a_drive_link():
    row = {"drive_id": "1AbC-_9", "title": "Plan", "type": "note", "domain": "business/mhb",
           "web_url": "https://docs.google.com/document/d/1AbC-_9/edit"}  # fmt: skip
    capped, _ = budget.search([row], 0)
    assert "web_url" not in capped[0]  # the shape the console really receives
    assert (
        shape_search({"results": capped})[0]["link"] == "https://drive.google.com/open?id=1AbC-_9"
    )
    assert shape_search({"results": [row]})[0]["link"] == row["web_url"]  # the real one wins
    for bad in ("a&b=1", "../x", "", None, 7):
        assert shape_search({"results": [{"drive_id": bad, "title": "t"}]})[0]["link"] is None
