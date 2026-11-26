"""W2-17: personalized PageRank as one more ranker of the v2 search. It walks only the links between notes the caller can see,
adds nothing when off, and is deterministic."""

from __future__ import annotations

from typing import Any

from brain import search
from brain.eval import runner


def row(drive_id: str, title: str, summary: str = "", **kw: Any) -> dict[str, Any]:
    return {
        "drive_id": drive_id,
        "title": title,
        "summary": summary,
        "tags": [],
        "aliases": [],
        "successors": [],
        **kw,
    }


CORPUS = [
    row("a", "Atlas billing", "invoices and billing"),
    row("b", "Pricing table", "numbers"),  # linked to a, shares no word with the query
    row("c", "Billing archive", "old invoices"),
    row("d", "Garden", "plants"),
]
EDGES = [
    {"s": "a", "t": "b"},
    {"s": "b", "t": "hidden"},
    {"s": "hidden", "t": "d"},
    {"s": "d", "t": "d"},
]


def test_the_walk_reaches_linked_notes_only_through_visible_ones():
    index = search.Ranking(CORPUS)
    index.link(EDGES)
    assert index.links == {"a": {"b"}, "b": {"a"}}  # nothing through the note the caller cannot see
    assert search.pagerank(index.links, {"a": 1.0})[:2] == ["a", "b"]
    assert "d" not in search.pagerank(index.links, {"a": 1.0})
    assert search.pagerank(index.links, {}) == []
    # a seed without links keeps its own weight
    assert search.pagerank(index.links, {"c": 1.0}) == ["c"]


def test_off_is_the_ranking_as_before_and_on_adds_the_neighbour():
    index = search.Ranking(CORPUS)
    index.link(EDGES)
    off = search.rank(index, "billing invoices", 8)
    assert off == search.rank(search.Ranking(CORPUS), "billing invoices", 8)
    assert [h["drive_id"] for h in off] == ["a", "c"]
    on = search.rank(index, "billing invoices", 8, ppr=True)
    assert [h["drive_id"] for h in on] == ["a", "c", "b"] and on[-1]["matched_by"] == ["graph"]
    assert on == search.rank(index, "billing invoices", 8, ppr=True)


def test_filters_hold_for_what_the_walk_brings_in():
    rows = [row("a", "Atlas billing", type="project"), row("b", "Pricing", type="note")]
    index = search.Ranking(rows)
    index.link([{"s": "a", "t": "b"}])
    assert [h["drive_id"] for h in search.rank(index, "billing", 8, type_="project", ppr=True)] == [
        "a"
    ]


class Reader:
    vector_enabled = False

    def __init__(self) -> None:
        self.asked: list[str] = []

    async def corpus(self, access):
        self.asked.append("corpus")
        return CORPUS

    async def graph_edges(self, access, limit):
        self.asked.append("edges")
        return EDGES, False

    async def corpus_stamp(self, access):
        return (4, "t")


async def test_links_are_read_only_when_asked_and_cached_apart():
    reader, who = Reader(), runner.caller()
    await search.search(reader, who, "billing", 8, None, [], "text")
    assert reader.asked == ["corpus"]
    got = await search.search(reader, who, "billing", 8, None, [], "text", ppr=True)
    assert reader.asked == ["corpus", "corpus", "edges"] and "b" in [h["drive_id"] for h in got]
    await search.search(reader, who, "billing", 8, None, [], "text", ppr=True)
    assert len(reader.asked) == 3  # kept until the stamp changes


def test_the_eval_knows_the_config():
    assert runner.CONFIGS["v2-ppr"] == "hybrid"
