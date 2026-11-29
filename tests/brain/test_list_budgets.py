"""CONTEXT-DIET: list tools answer one short row per note a page at a time, stale notes say so, search can keep one project."""

from __future__ import annotations

from brain.mcp import budget
from brain.usage import estimate_tokens
from tests.brain.mcp_fakes import N
from tests.brain.test_mcp_server import LOCAL, open_stack, parse


def notes(count: int) -> list[N]:
    return [
        N(f"d{i:02d}", f"Note {i:02d}", "business/mhb", summary="word " * 60, tags=["x"])
        for i in range(count)
    ]


def test_list_rows_are_short_and_paged():
    rows = [{"drive_id": f"d{i}", "title": "t", "summary": "s" * 900, "tags": ["x"], "path": "p.md", "web_url": "https://d",
             "modified_time": "2026-11-01T00:00:00Z", "stale": i == 0, "superseded": False} for i in range(100)]  # fmt: skip
    hits, more = budget.search(rows, 0, budget.LIST_TOKENS, budget.LIST_KEYS)
    assert estimate_tokens(hits) <= budget.LIST_TOKENS + 50
    assert more == f"{100 - len(hits)} more; call with offset={len(hits)}"
    assert len(hits[0]["summary"]) == 200 and hits[0]["tags"] == ["x"] and hits[0]["web_url"]
    assert hits[0]["stale"] is True and "stale" not in hits[1]


async def test_list_notes_pages_under_the_cap(tmp_path):
    async with open_stack(tmp_path, budgets=True, notes=notes(40)) as stack:
        async with stack.session(await stack.agent("alice", "local", LOCAL)) as session:
            first = parse(await session.call_tool("list_notes", {"limit": 40}))
            got = len(first["results"])
            assert 0 < got < 40 and first["more"].endswith(f"offset={got}")
            rest = parse(await session.call_tool("list_notes", {"limit": 40, "offset": got}))
        assert rest["results"][0]["drive_id"] == f"d{got:02d}"
        assert "stale_note" not in first


async def test_search_keeps_one_project(tmp_path):
    two = [N("a", "acme plan", "business/mhb"), N("b", "acme other", "business/mhbx")]
    async with open_stack(tmp_path, notes=two) as stack:
        async with stack.session(await stack.agent("alice", "local", LOCAL)) as session:
            all_ = parse(await session.call_tool("search_notes", {"query": "acme"}))
            one = parse(
                await session.call_tool("search_notes", {"query": "acme", "domain": "business/mhb"})
            )
        assert {r["drive_id"] for r in all_["results"]} == {"a", "b"}
        assert [r["drive_id"] for r in one["results"]] == ["a"]
