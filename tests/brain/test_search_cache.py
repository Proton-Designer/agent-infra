"""W2-4b: the cached, pre-filtered ranking gives exactly what ranking the whole corpus gave, and never outlives a change."""

from __future__ import annotations

import math
import random
from collections import Counter
from typing import Any

from brain import search
from brain.mcp.access import Access

WORDS = "alpha beta gamma delta grid vehicle health plan client invoice roadmap deen garden".split()


def whole_corpus_bm25(corpus, query: str) -> list[str]:
    """TASK-219's ranking as it was: tokenize every note for every query."""
    tag_count = Counter(t for r in corpus for t in set(r.get("tags") or []))
    common = {t for t, n in tag_count.items() if n > search.COMMON_TAG}
    docs = []
    for row in corpus:
        tf: Counter[str] = Counter()
        length = 0.0
        for name, tokens in search._fields(row, common).items():  # noqa: SLF001
            length += search.FIELDS[name] * len(tokens)
            for t in tokens:
                tf[t] += search.FIELDS[name]  # type: ignore[assignment]
        docs.append((row["drive_id"], tf, length))
    if not docs:
        return []
    average = sum(d[2] for d in docs) / len(docs) or 1.0
    terms = set(search.words(query))
    df = {t: sum(t in tf for _, tf, _ in docs) for t in terms}
    scored = []
    for drive_id, tf, length in docs:
        score = sum(
            math.log(1 + (len(docs) - df[t] + 0.5) / (df[t] + 0.5))
            * tf[t] * (search.K1 + 1) / (tf[t] + search.K1 * (1 - search.B + search.B * length / average))
            for t in terms if t in tf
        )  # fmt: skip
        if score > 0:
            scored.append((-score, drive_id))
    return [d for _, d in sorted(scored)]


def corpus(rng: random.Random, n: int) -> list[dict[str, Any]]:
    out = []
    for i in range(n):
        out.append({
            "drive_id": f"d{i:03d}", "title": " ".join(rng.sample(WORDS, rng.randint(0, 3))), "type": rng.choice(["note", "person"]),
            "aliases": rng.sample(WORDS, rng.randint(0, 2)), "tags": rng.sample(WORDS, rng.randint(0, 3)),
            "summary": " ".join(rng.choice(WORDS) for _ in range(rng.randint(0, 20))),
            "superseded": rng.random() < 0.15, "successors": [f"d{rng.randrange(n):03d}"] if rng.random() < 0.15 else [],
            "status": None, "maturity": rng.choice([None, "draft", "core"]), "verification": None,
        })  # fmt: skip
    return out


def test_the_ranking_is_the_same_as_ranking_the_whole_corpus():
    rng = random.Random(4)
    for case in range(300):
        notes = corpus(rng, rng.choice([0, 1, 5, 40, 120]))
        index = search.Ranking(notes)
        query = " ".join(rng.choice([*WORDS, "nothing", "Alpha"]) for _ in range(rng.randint(1, 4)))
        assert index.bm25(query) == whole_corpus_bm25(notes, query), (case, query)
        if notes:
            query = rng.choice([notes[0]["title"], query])
        used = {r["drive_id"] for r in notes[::2]} if case % 3 else None
        wanted_type = rng.choice([None, "person"])
        tags = rng.choice([[], [rng.choice(WORDS)]])
        vectors = [r["drive_id"] for r in rng.sample(notes, min(len(notes), 7))] + ["gone"]
        assert search.rank(index, query, 8, wanted_type, tags, vectors, used) == search.rank(
            notes, query, 8, wanted_type, tags, vectors, used
        )


class Reader:
    vector_enabled = False

    def __init__(self) -> None:
        self.rows: dict[tuple, list[dict[str, Any]]] = {}
        self.version, self.loads = 1, 0

    async def corpus_stamp(self, access: Access):
        return (self.version, len(self.rows.get(access.domains, [])))

    async def corpus(self, access: Access):
        self.loads += 1
        return list(self.rows.get(access.domains, []))


def who(*domains: str) -> Access:
    return Access("a", "external", False, domains, False, False)


def note(i: str, title: str) -> dict[str, Any]:
    return {"drive_id": i, "title": title, "tags": [], "aliases": [], "summary": ""}


async def ids(reader, access) -> list[str]:
    return [h["drive_id"] for h in await search.search(reader, access, "alpha", 8, None, [])]


async def test_the_cache_is_per_scope_and_never_outlives_a_change():
    reader = Reader()
    reader.rows = {("business",): [note("b", "alpha")], ("personal",): [note("p", "alpha")]}
    for _ in range(3):
        assert await ids(reader, who("business")) == ["b"] and await ids(
            reader, who("personal")
        ) == ["p"]
    assert reader.loads == 2  # one build per scope
    reader.rows[("business",)] = []  # turned private: the count in the stamp moves
    assert await ids(reader, who("business")) == []
    reader.version = 2  # rewritten
    reader.rows[("personal",)] = [note("q", "alpha")]
    assert await ids(reader, who("personal")) == ["q"]
    for i in range(search.CACHED_SCOPES + 3):
        await ids(reader, who(f"d{i}"))
    assert len(reader.__dict__["_rankings"]) == search.CACHED_SCOPES


async def test_a_reader_without_a_stamp_is_not_cached():
    class NoStamp(Reader):
        corpus_stamp = None  # type: ignore[assignment]

    reader = NoStamp()
    reader.rows = {("business",): [note("b", "alpha")]}
    await ids(reader, who("business"))
    await ids(reader, who("business"))
    assert reader.loads == 2
