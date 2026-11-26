"""Brain v2 search (TASK-219, BRAIN_SEARCH=hybrid): exact name + BM25 over note METADATA (+ vector when embeddings are on), fused with
weighted reciprocal rank fusion, then a few capped priors. Never reads a body, calls no model, writes nothing.

Visibility comes first: the corpus handed in holds only notes this caller may see, so word and tag frequencies, ranks, scores and the
"superseded by" titles cannot be shaped by anything hidden. (That is why BM25 runs here and not in the Neo4j full-text index.)"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Sequence
from typing import Any

from brain.parser import normalize_name

POOL = 50  # candidates taken from each ranker
RRF_K = 60
WEIGHTS = {"exact": 2.0, "text": 1.0, "vector": 1.0}
FIELDS = {"title": 3.0, "aliases": 3.0, "tags": 2.0, "summary": 1.0}
COMMON_TAG = 10  # a tag on more (visible) notes than this says nothing about any of them
K1, B = 1.2, 0.75
PRIOR_MIN, PRIOR_MAX = 0.5, 1.2
HIDDEN_FIELDS = ("aliases", "maturity", "verification", "successors")
_WORD = re.compile(r"[^\W_]+")


def words(text: str) -> list[str]:
    return _WORD.findall((text or "").casefold())


def _fields(row: dict[str, Any], common: set[str]) -> dict[str, list[str]]:
    tags = [t for t in row.get("tags") or [] if t not in common]
    return {
        "title": words(row.get("title") or ""),
        "aliases": words(" ".join(row.get("aliases") or [])),
        "tags": words(" ".join(tags)),
        "summary": words(row.get("summary") or ""),
    }


def bm25(corpus: Sequence[dict[str, Any]], query: str) -> list[str]:
    """Ids of the notes matching any query word, best first (BM25 over weighted field counts)."""
    tag_count = Counter(t for r in corpus for t in set(r.get("tags") or []))
    common = {t for t, n in tag_count.items() if n > COMMON_TAG}
    docs: list[tuple[str, Counter[str], float]] = []
    for row in corpus:
        tf: Counter[str] = Counter()
        length = 0.0
        for name, tokens in _fields(row, common).items():
            length += FIELDS[name] * len(tokens)
            for t in tokens:
                tf[t] += FIELDS[name]  # type: ignore[assignment] - weighted counts
        docs.append((row["drive_id"], tf, length))
    if not docs:
        return []
    average = sum(d[2] for d in docs) / len(docs) or 1.0
    terms = set(words(query))
    df = {t: sum(t in tf for _, tf, _ in docs) for t in terms}
    scored = []
    for drive_id, tf, length in docs:
        score = sum(
            math.log(1 + (len(docs) - df[t] + 0.5) / (df[t] + 0.5))
            * tf[t] * (K1 + 1) / (tf[t] + K1 * (1 - B + B * length / average))
            for t in terms if t in tf
        )  # fmt: skip
        if score > 0:
            scored.append((-score, drive_id))
    return [drive_id for _, drive_id in sorted(scored)]


def exact(corpus: Sequence[dict[str, Any]], query: str) -> list[str]:
    key = normalize_name(query)
    return sorted(
        r["drive_id"]
        for r in corpus
        if key and key in {normalize_name(n) for n in [r.get("title") or "", *(r.get("aliases") or [])]}
    )  # fmt: skip


def prior(row: dict[str, Any], used: set[str] | None) -> float:
    """`used` = ids read in the last 60 days, or None while the usage log is too young to say."""
    p = 1.0
    if row.get("superseded"):
        p *= 0.4
    if "needs-verification" in {
        row.get("status"),
        row.get("verification"),
        *(row.get("tags") or []),
    }:
        p *= 0.85
    p *= {"draft": 0.9, "core": 1.1}.get(
        str(row.get("maturity")), 1.0
    )  # maturity, not status: a draft SPEC is often the answer
    if used is not None and row["drive_id"] not in used:
        p *= 0.9  # rank only: nothing is ever deleted for being unused
    return max(PRIOR_MIN, min(PRIOR_MAX, p))


def _successors(start: str, by_id: dict[str, dict[str, Any]]) -> set[str]:
    """Every visible note that replaces `start`, directly or through others (never `start` itself)."""
    seen: set[str] = set()
    todo = list(by_id[start].get("successors") or [])
    while todo:
        i = todo.pop()
        if i not in seen and i in by_id:
            seen.add(i)
            todo += by_id[i].get("successors") or []
    seen.discard(start)
    return seen


def _fold(
    order: list[str], by_id: dict[str, dict[str, Any]], k: int
) -> tuple[set[str], dict[str, list[str]]]:
    """A superseded note whose successor is IN THE RESULTS only repeats it: leave it out and say so on the successor. A successor that
    does not make the first k drops nothing (the old note is the only answer then). Notes that name each other keep the best ranked one.
    Returns (ids left out, successor id -> titles it replaces)."""
    rank_of = {i: n for n, i in enumerate(order)}
    newer = {i: _successors(i, by_id) for i in order}

    def replaced_by(i: str, shown: list[str]) -> list[str]:
        return [
            j
            for j in shown
            if j in newer[i] and not (i in newer.get(j, set()) and rank_of[i] < rank_of[j])
        ]

    dropped: set[str] = set()
    while True:  # leaving one out lets another into the first k, which may in turn replace something: until nothing changes
        shown = [i for i in order if i not in dropped][:k]
        more = {i for i in order if i not in dropped and replaced_by(i, shown)}
        if not more:
            break
        dropped |= more
    shown = [i for i in order if i not in dropped][:k]
    replaces: dict[str, list[str]] = {}
    for i in sorted(dropped):
        if by := replaced_by(i, shown):
            replaces.setdefault(by[0], []).append(by_id[i].get("title") or i)
    return dropped, replaces


def rank(
    corpus: Sequence[dict[str, Any]],
    query: str,
    k: int,
    type_: str | None = None,
    tags: Sequence[str] = (),
    vector_ids: Sequence[str] = (),
    used: set[str] | None = None,
) -> list[dict[str, Any]]:
    def wanted(r: dict[str, Any]) -> bool:
        return (type_ is None or r.get("type") == type_) and all(
            t in (r.get("tags") or []) for t in tags
        )

    by_id = {r["drive_id"]: r for r in corpus}
    allowed = {i for i, r in by_id.items() if wanted(r)}
    rankings = {
        "exact": exact(corpus, query),
        "text": bm25(corpus, query),
        "vector": list(vector_ids),
    }
    scores: dict[str, float] = {}
    matched: dict[str, list[str]] = {}
    for name, ids in rankings.items():
        for position, drive_id in enumerate([i for i in ids if i in allowed][:POOL], start=1):
            scores[drive_id] = scores.get(drive_id, 0.0) + WEIGHTS[name] / (RRF_K + position)
            matched.setdefault(drive_id, []).append(name)
    scores = {i: s * prior(by_id[i], used) for i, s in scores.items()}

    order = sorted(scores, key=lambda i: (-scores[i], i))
    dropped, replaces = _fold(order, by_id, k)

    out = []
    for drive_id in [i for i in order if i not in dropped][:k]:
        row = by_id[drive_id]
        hit = {key: v for key, v in row.items() if key not in HIDDEN_FIELDS}
        hit |= {"score": scores[drive_id], "matched_by": matched[drive_id]}
        newer = [by_id[s].get("title") for s in row.get("successors") or [] if s in by_id]
        if newer:
            hit["superseded_by"] = newer
        if drive_id in replaces:
            hit["supersedes"] = replaces[drive_id]
        out.append(hit)
    return out


async def search(
    reader: Any,
    access: Any,
    query: str,
    k: int,
    type_: str | None,
    tags: list[str],
    mode: str = "hybrid",
    used: set[str] | None = None,
) -> list[dict[str, Any]]:
    corpus = await reader.corpus(access)
    vector_ids: list[str] = []
    if mode == "hybrid" and reader.vector_enabled:
        vector_ids = await reader.vector_candidates(access, query, type_, tags, POOL)
    return rank(corpus, query, k, type_, tags, vector_ids, used)
