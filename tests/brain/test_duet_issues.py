"""TASK-122 (Duet's issues): lenient frontmatter, `since` normalisation, recent_changes hint."""

from __future__ import annotations

import pytest

from brain.docs import normalize_export
from brain.mcp.tools import BrainError, normalize_since
from brain.parser import parse_note

DOC_EXPORT = (
    "\\---  \ntype: area  \ntitle: librarian-state  \naliases: \\[Librarian state\\]  \n"
    "tags: \\[librarian, agent-state\\]  \n"
    "summary: Working state of the librarian agent: last review pass, change marker.  \n"
    "status: active  \ncreated: 2026-11-23  \n\\---  \n  \n\\# Librarian state\n"
)


def test_unquoted_colon_in_summary_keeps_type_and_tags():
    n = parse_note(normalize_export(DOC_EXPORT), filename="x.md", path="_Agents/x.md")
    assert n.type == "area" and n.tags == ["librarian", "agent-state"]
    assert n.parse_error and "ScannerError" in n.parse_error  # still reported, nothing hidden
    assert n.title == "librarian-state"


def test_lenient_frontmatter_never_widens_scope_or_unprivates():
    text = "---\nsummary: a: b\nvisibility: private\n---\nbody"
    assert parse_note(text, filename="x.md", path="a/b/x.md").private is True
    text = "---\nsummary: a: b\ndomain: system:agents\n---\nbody"
    n = parse_note(text, filename="x.md", path="business/mhb/x.md")
    assert n.domain == "business/mhb"


@pytest.mark.parametrize(
    "given,want",
    [
        (None, None),
        ("", None),
        ("2026-11-23T00:00Z", "2026-11-23T00:00:00.000Z"),
        ("2026-11-23", "2026-11-23T00:00:00.000Z"),
        ("2026-11-23T00:00:00+00:00", "2026-11-23T00:00:00.000Z"),
        ("2026-11-22T18:00:00-06:00", "2026-11-23T00:00:00.000Z"),
    ],
)
def test_since_is_normalised_to_drive_utc_text(given, want):
    assert normalize_since(given) == want


def test_bad_since_is_refused_not_silently_empty():
    with pytest.raises(BrainError):
        normalize_since("yesterday")
