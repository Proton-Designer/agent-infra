"""TASK-219: hybrid ranking over visible metadata. Pure ranking tests, the visibility leak test, and the flag in search_notes."""

from __future__ import annotations

from typing import Any

from brain import search
from brain.mcp.access import from_introspection
from brain.usage import UsageLog
from tests.brain.mcp_fakes import FakeReader, N


def row(i: str, title: str, summary: str = "", **kw: Any) -> dict[str, Any]:
    return {"drive_id": i, "title": title, "summary": summary, "type": "note", "tags": [], "aliases": [], "status": None,
            "superseded": False, "successors": [], **kw}  # fmt: skip


def ids(hits: list[dict[str, Any]]) -> list[str]:
    return [h["drive_id"] for h in hits]


def test_exact_title_or_alias_comes_first_and_title_outweighs_summary():
    corpus = [
        row("s", "Notes", "about pricing"),
        row("t", "Pricing guide"),
        row("a", "Money", aliases=["Pricing"]),
    ]
    got = search.rank(corpus, "pricing", 8)
    assert ids(got)[0] == "a" and got[0]["matched_by"] == ["exact", "text"]
    assert ids(search.rank([corpus[0], corpus[1]], "pricing", 8))[0] == "t"
    assert not {"aliases", "successors", "maturity"} & got[0].keys()
    assert search.rank(corpus, "nothing-like-it", 8) == []
    assert ids(search.rank(corpus, "pricing", 8, type_="decision")) == []


def test_a_tag_on_more_than_ten_notes_counts_for_nothing():
    common = [row(f"c{i:02d}", f"Note {i}", tags=["reel"]) for i in range(11)]
    assert search.rank(common, "reel", 8) == []
    assert len(search.rank(common[:10], "reel", 20)) == 10  # ten is still rare enough


def test_superseded_is_demoted_or_folded_into_its_successor():
    old = row("old", "Conventions old", "brain rules", superseded=True, successors=["new"])
    new = row("new", "Current rules", "brain")
    both = search.rank([old, new], "brain rules", 8)
    assert ids(both) == ["new"] and both[0]["supersedes"] == ["Conventions old"]
    # the successor does not match the query: the old one is shown, demoted, with the way to the new one
    alone = search.rank([old, row("new", "Zzz")], "conventions", 8)
    assert ids(alone) == ["old"] and alone[0]["superseded_by"] == ["Zzz"]


def test_priors_are_capped_and_unused_counts_only_with_a_log_old_enough(tmp_path):
    assert (
        search.prior(
            row("x", "t", superseded=True, maturity="draft", tags=["needs-verification"]), None
        )
        == 0.5
    )
    assert search.prior(row("x", "t", maturity="core"), None) == 1.1
    assert search.prior(row("x", "t"), used=set()) == 0.9
    assert search.prior(row("x", "t"), used={"x"}) == 1.0
    now = [1_000_000.0]
    log = UsageLog(str(tmp_path / "u.db"), clock=lambda: now[0])
    assert log.used_ids() is None
    log.record("a", "read_note", {"drive_id": "x"}, {})
    now[0] += 59 * 86400
    assert log.used_ids() is None  # nothing is "unused" before there are 60 days of log
    log.record("a", "get_note", {"drive_id": "y"}, {})
    now[0] += 2 * 86400
    assert log.used_ids() == {"y"}


async def test_nothing_hidden_can_appear_or_move_a_score_for_any_scope():
    visible = [
        N("v1", "Budget plan", "business", "money plan"),
        N("v2", "Garden", "business", "plan"),
    ]
    hidden = [
        N("h1", "Budget plan secret", "personal/deen", "money plan", tags=["t"]),
        N("h2", "Money plan plan", "personal/health", "budget"),
    ]  # fmt: skip
    visible[0].rels = [("SUPERSEDED_BY", "h1")]  # a hidden successor is neither named nor acted on
    for scopes in (["brain:read:business"], ["brain:read:business", "brain:read:personal"]):
        access = from_introspection({"agent_id": "a", "tier": "external", "scopes": scopes})
        assert access is not None
        got = await search.search(FakeReader(visible + hidden), access, "budget plan", 8, None, [])
        assert "h1" not in ids(got) and "secret" not in str(got) and "superseded_by" not in str(got)
        if len(scopes) == 1:
            without = await search.search(FakeReader(visible), access, "budget plan", 8, None, [])
            assert (
                got == without
            )  # same results and same scores as if the hidden notes did not exist


def test_a_superseded_note_stays_when_its_successor_is_not_among_the_results():
    old = row("old", "Pricing", "pricing", superseded=True, successors=["new"])
    new = row("new", "Zeta", "mentions pricing once among many other unrelated words here")
    other = [row(f"o{i}", f"Pricing {i}", "pricing") for i in range(3)]
    got = search.rank([old, new, *other], "pricing", 3)
    assert "old" in ids(got) and "new" not in ids(got)  # the exact-title answer is not lost
    assert next(h for h in got if h["drive_id"] == "old")["superseded_by"] == ["Zeta"]
    wide = search.rank([old, new, *other], "pricing", 8)  # the successor is in these results
    assert "old" not in ids(wide) and next(h for h in wide if h["drive_id"] == "new")[
        "supersedes"
    ] == ["Pricing"]


def test_notes_that_name_each_other_keep_one_and_chains_end_at_the_newest():
    a = row("a", "Rules one", "brain rules", superseded=True, successors=["b"])
    b = row("b", "Rules two", "brain rules", superseded=True, successors=["a"])
    got = search.rank([a, b], "brain rules", 8)
    assert len(got) == 1 and got[0]["supersedes"] in (["Rules one"], ["Rules two"])
    three = [
        row(i, f"Plan {i}", "plan", superseded=True, successors=[n])
        for i, n in (("a", "b"), ("b", "c"), ("c", "a"))
    ]
    assert len(search.rank(three, "plan", 8)) == 1
    chain = [row("a", "V1", "plan", superseded=True, successors=["b"]), row("b", "V2", "plan", superseded=True, successors=["c"]),
             row("c", "V3", "plan")]  # fmt: skip
    got = search.rank(chain, "plan", 8)
    assert ids(got) == ["c"] and sorted(got[0]["supersedes"]) == ["V1", "V2"]
    gap = [
        chain[0],
        row("b", "V2", "nothing", superseded=True, successors=["c"]),
        chain[2],
    ]  # the middle one does not match
    assert ids(search.rank(gap, "plan", 8)) == ["c"]


def test_a_broken_usage_log_never_breaks_a_search(tmp_path):
    log = UsageLog(str(tmp_path / "u.db"))
    log.db.execute("DROP TABLE calls")
    assert log.used_ids() is None
