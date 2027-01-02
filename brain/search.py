"""Brain v2 search (TASK-219, BRAIN_SEARCH=hybrid): exact name + BM25 over note METADATA (+ vector when embeddings are on), fused with
weighted reciprocal rank fusion, then a few capped priors. Never reads a body, calls no model, writes nothing.

Visibility comes first: the corpus handed in holds only notes this caller may see, so word and tag frequencies, ranks, scores and the
"superseded by" titles cannot be shaped by anything hidden. (That is why BM25 runs here and not in the Neo4j full-text index.)"""

from __future__ import annotations

import math
import re
from collections import Counter, OrderedDict
from collections.abc import Sequence
from itertools import islice
from typing import Any

from brain.parser import normalize_name

POOL = 50  # candidates taken from each ranker
RRF_K = 60
WEIGHTS = {"exact": 2.0, "text": 1.0, "vector": 1.0, "graph": 1.0}
# W2-17 (BRAIN_PPR=1, Brain §3.4): personalized PageRank over the links between the notes the caller can see, started from
# what the other rankers found best. Fixed before the eval was run, not tuned to it.
DAMPING, ITERATIONS, SEEDS = 0.85, 30, 10
MAX_LINKS = 12_000
FIELDS = {"title": 3.0, "aliases": 3.0, "tags": 2.0, "summary": 1.0}
ABSTRACT_FIELDS = {"abstract": 1.0, "topics": 1.5}  # BRAIN_ABSTRACT_TEXT
COMMON_TAG = 10  # a tag on more (visible) notes than this says nothing about any of them
K1, B = 1.2, 0.75
PRIOR_MIN, PRIOR_MAX = 0.5, 1.2
HIDDEN_FIELDS = ("aliases", "maturity", "verification", "successors", "abstract", "topics")
_WORD = re.compile(r"[^\W_]+")
# Words that say nothing about what is asked: PostgreSQL's English stop word list as it stands (src/backend/snowball/stopwords/english.stop)
COMMON_WORDS = frozenset(
    """
    i me my myself we our ours ourselves you your yours yourself yourselves he him his himself she her hers herself it
    its itself they them their theirs themselves what which who whom this that these those am is are was were be been
    being have has had having do does did doing a an the and but if or because as until while of at by for with about
    against between into through during before after above below to from up down in out on off over under again further
    then once here there when where why how all any both each few more most other some such no nor not only own same so
    than too very s t can will just don should now
    """.split()
)
OWNER = "ayman"  # in many titles and most questions: his name says who asks, seldom what about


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


def pagerank(links: dict[str, set[str]], seeds: dict[str, float]) -> list[str]:
    """Notes by how much of a random walk that keeps restarting at the seeds ends on them (links read both ways), best first.
    Only notes a walk can reach from a seed are returned. Deterministic."""
    total = sum(seeds.values())
    if not total:
        return []
    restart = {i: w / total for i, w in seeds.items()}
    rank_ = dict(restart)
    for _ in range(ITERATIONS):
        nxt = {i: (1 - DAMPING) * w for i, w in restart.items()}
        for node, score in rank_.items():
            near = links.get(node)
            if not near:  # a note with no links hands its walk back to the seeds
                for i, w in restart.items():
                    nxt[i] += DAMPING * score * w
                continue
            share = DAMPING * score / len(near)
            for other in near:
                nxt[other] = nxt.get(other, 0.0) + share
        rank_ = nxt
    return sorted((i for i, s in rank_.items() if s > 0), key=lambda i: (-rank_[i], i))


class Ranking:
    """Everything about one caller's corpus that does not depend on the query: built once, then each query only looks at the
    notes its words or its name point to (W2-4b). The scores are the same arithmetic as ranking the whole corpus."""

    def __init__(self, corpus: Sequence[dict[str, Any]], abstract: bool = False) -> None:
        weights = FIELDS | ABSTRACT_FIELDS if abstract else FIELDS
        self.by_id = {r["drive_id"]: r for r in corpus}
        self.links: dict[str, set[str]] = {}  # filled by `link` (W2-17)
        tag_count = Counter(t for r in corpus for t in set(r.get("tags") or []))
        common = {t for t, n in tag_count.items() if n > COMMON_TAG}
        self.postings: dict[
            str, list[tuple[str, float, float]]
        ] = {}  # word -> (id, weighted count, weighted length)
        self.names: dict[str, set[str]] = {}
        total = 0.0
        for row in corpus:
            tf: Counter[str] = Counter()
            length = 0.0
            fields = _fields(row, common)
            if abstract:
                fields |= {
                    "abstract": words(row.get("abstract") or ""),
                    "topics": words(" ".join(row.get("topics") or [])),
                }
            for name, tokens in fields.items():
                length += weights[name] * len(tokens)
                for t in tokens:
                    tf[t] += weights[name]  # type: ignore[assignment] - weighted counts
            total += length
            for t, n in tf.items():
                self.postings.setdefault(t, []).append((row["drive_id"], n, length))
            for n in [row.get("title") or "", *(row.get("aliases") or [])]:
                self.names.setdefault(normalize_name(n), set()).add(row["drive_id"])
        self.count = len(corpus)
        self.average = total / self.count or 1.0 if self.count else 1.0

    def bm25(self, query: str) -> list[str]:
        """Ids of the notes matching any query word, best first (BM25 over weighted field counts). Common words and the owner's name
        count only when the other words find nothing: "Ayman" alone, or a question made of common words, is still looked up."""
        asked = set(words(query))
        known = asked - COMMON_WORDS
        return self._bm25(known - {OWNER}) or self._bm25(known) or self._bm25(asked)

    def _bm25(self, terms: set[str]) -> list[str]:
        parts: dict[str, list[float]] = {}
        for t in terms:
            found = self.postings.get(t)
            if not found:
                continue
            idf = math.log(1 + (self.count - len(found) + 0.5) / (len(found) + 0.5))
            for drive_id, n, length in found:
                parts.setdefault(drive_id, []).append(
                    idf * n * (K1 + 1) / (n + K1 * (1 - B + B * length / self.average))
                )
        scored = [(-score, drive_id) for drive_id, p in parts.items() if (score := sum(p)) > 0]
        return [drive_id for _, drive_id in sorted(scored)]

    def exact(self, query: str) -> list[str]:
        key = normalize_name(query)
        return sorted(self.names.get(key, ())) if key else []

    def link(self, edges: Sequence[dict[str, Any]]) -> None:
        """Take the {s, t} links among THIS corpus: a link with an end the caller cannot see does not exist here."""
        for e in edges:
            a, b = e["s"], e["t"]
            if a != b and a in self.by_id and b in self.by_id:
                self.links.setdefault(a, set()).add(b)
                self.links.setdefault(b, set()).add(a)


def bm25(corpus: Sequence[dict[str, Any]], query: str) -> list[str]:
    return Ranking(corpus).bm25(query)


def exact(corpus: Sequence[dict[str, Any]], query: str) -> list[str]:
    return Ranking(corpus).exact(query)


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
    corpus: Sequence[dict[str, Any]] | Ranking,
    query: str,
    k: int,
    type_: str | None = None,
    tags: Sequence[str] = (),
    vector_ids: Sequence[str] = (),
    used: set[str] | None = None,
    ppr: bool = False,
) -> list[dict[str, Any]]:
    def wanted(i: str) -> bool:
        r = by_id.get(i)
        return (
            r is not None
            and (type_ is None or r.get("type") == type_)
            and all(t in (r.get("tags") or []) for t in tags)
        )

    index = corpus if isinstance(corpus, Ranking) else Ranking(corpus)
    by_id = index.by_id
    rankings = {
        "exact": index.exact(query),
        "text": index.bm25(query),
        "vector": list(vector_ids),
    }
    if ppr and index.links:
        seeds: dict[str, float] = {}
        for ids in list(
            rankings.values()
        ):  # a note several rankers put near the top starts more of the walks
            for position, drive_id in enumerate(islice(filter(wanted, ids), SEEDS), start=1):
                seeds[drive_id] = seeds.get(drive_id, 0.0) + 1 / position
        rankings["graph"] = pagerank(index.links, seeds)
    scores: dict[str, float] = {}
    matched: dict[str, list[str]] = {}
    for name, ids in rankings.items():
        for position, drive_id in enumerate(islice(filter(wanted, ids), POOL), start=1):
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


CACHED_SCOPES = 8  # rankings kept per reader: one per distinct set of domains a caller may see


async def _built(reader: Any, access: Any, links: bool) -> Ranking:
    built = Ranking(await reader.corpus(access), getattr(reader, "abstract_text", False))
    if links:  # through the same scope door: both ends of every link are checked for this caller
        edges, _ = await reader.graph_edges(access, MAX_LINKS)
        built.link(edges)
    return built


async def ranking_for(reader: Any, access: Any, links: bool = False) -> Ranking:
    """The caller's ranking, kept while the graph says nothing it was built from has changed. The stamp is read on EVERY search
    through the same scope door as the corpus, so a note that turned private or moved away is gone from the next answer.

    Held in memory only, and only what the corpus query returns (the graph's pointer metadata). A reader without a stamp
    is not cached."""
    stamp_of = getattr(reader, "corpus_stamp", None)
    if stamp_of is None:
        return await _built(reader, access, links)
    key = (
        access.all_domains,
        tuple(access.domains),
        tuple(access.deny),
        links,
        getattr(reader, "abstract_text", False),
    )
    cache: OrderedDict[Any, tuple[Any, Ranking]] = reader.__dict__.setdefault(
        "_rankings", OrderedDict()
    )
    stamp = await stamp_of(access)  # read BEFORE the corpus: a change in between rebuilds next time
    held = cache.get(key)
    if held and held[0] == stamp:
        cache.move_to_end(key)
        return held[1]
    built = await _built(reader, access, links)
    cache[key] = (stamp, built)
    cache.move_to_end(key)
    while len(cache) > CACHED_SCOPES:
        cache.popitem(last=False)
    return built


async def search(
    reader: Any,
    access: Any,
    query: str,
    k: int,
    type_: str | None,
    tags: list[str],
    mode: str = "hybrid",
    used: set[str] | None = None,
    ppr: bool = False,
) -> list[dict[str, Any]]:
    corpus = await ranking_for(reader, access, ppr)
    vector_ids: list[str] = []
    if mode == "hybrid" and reader.vector_enabled:
        vector_ids = await reader.vector_candidates(access, query, type_, tags, POOL)
    return rank(corpus, query, k, type_, tags, vector_ids, used, ppr)
