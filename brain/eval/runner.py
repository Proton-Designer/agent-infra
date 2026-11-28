"""Ask every question through the reader brain-mcp uses (in-process) and score the rankings.

The report holds question ids, classes and numbers only: no query text, note ids or titles, so it can be kept with the audit."""

from __future__ import annotations

import time
from collections.abc import Sequence
from statistics import fmean
from typing import Any

from brain import search
from brain.eval import latency, metrics
from brain.eval.questions import DRAFT, Question
from brain.mcp.access import Access, from_introspection
from brain.mcp.reader import BrainReader
from brain.mcp.tools import wrap
from brain.usage import estimate_tokens

# v1 = text only; hybrid = what search_notes does by default; v2 = BRAIN_SEARCH=hybrid (brain/search.py, no usage prior);
# v2-novec = the same without the vector list (identical to v2 where embeddings are off)
# v2-abstract = v2 with BRAIN_ABSTRACT_TEXT on (abstract/topics in BM25 too); `v2` is always with it off. One index for both: the
# vectors hold the abstracts whenever the indexer ran with BRAIN_ABSTRACT, in either config
CONFIGS = {
    "v1": "text",
    "hybrid": "hybrid",
    "v2": "hybrid",
    "v2-novec": "text",
    "v2-ppr": "hybrid",
    "v2-abstract": "hybrid",
}


def caller(domains: Sequence[str] = ()) -> Access:
    """Whose eyes: the owner (default), or an agent holding only these domain grants. Same rules as a real token."""
    scopes = [f"brain:read:{d}" for d in domains] or ["brain:read"]
    access = from_introspection({"agent_id": "brain-eval", "tier": "owner" if not domains else "external", "scopes": scopes})  # fmt: skip
    if access is None:
        raise ValueError("these domains grant nothing")
    return access


async def _ask(
    reader: BrainReader, access: Access, query: str, config: str
) -> list[dict[str, Any]]:
    if config.startswith("v2"):
        reader.abstract_text = config == "v2-abstract"  # type: ignore[attr-defined] - read by search's ranking and the corpus
        hits = await search.search(
            reader, access, query, metrics.K, None, [], CONFIGS[config], ppr=config.endswith("-ppr")
        )
        return [{k: v for k, v in h.items() if k != "matched_by"} for h in hits]
    return await reader.search(access, query, metrics.K, None, [], CONFIGS[config])


async def run_config(
    reader: BrainReader,
    access: Access,
    questions: Sequence[Question],
    config: str,
    repeat: int = 1,
) -> list[dict[str, Any]]:
    """`repeat`: how many timed searches per question (the first answer is the one scored)."""
    rows = []
    scored = [q for q in questions if any(q.grades.values())]
    if scored:  # one untimed call: a cold page cache and query plan are not what is compared
        await _ask(reader, access, scored[0].query, config)
    for q in questions:
        if not any(q.grades.values()):
            continue  # nothing to score against (counted as skipped in the report)
        times: list[float] = []
        hits: list[dict[str, Any]] = []
        for i in range(max(1, repeat)):
            start = time.perf_counter()
            got = await _ask(reader, access, q.query, config)
            times.append((time.perf_counter() - start) * 1000)
            if i == 0:
                hits = got
        ranked = [h["drive_id"] for h in hits]
        rows.append({
            "id": q.id,
            "class": q.cls,
            "ndcg": metrics.ndcg_at_k(ranked, q.grades),
            "recall": metrics.recall_at_k(ranked, q.grades),
            "tokens": estimate_tokens(wrap(results=hits)),
            "results": len(ranked),
            "ms": [round(t, 3) for t in times],
        })  # fmt: skip
    return rows


def summarise(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    if not rows:
        return {"questions": 0}
    return {
        "questions": len(rows),
        "ndcg": fmean(r["ndcg"] for r in rows),
        "recall": fmean(r["recall"] for r in rows),
        "tokens": fmean(r["tokens"] for r in rows),
        "empty": sum(r["results"] == 0 for r in rows),
    } | latency.summary([t for r in rows for t in r["ms"]])


def _section(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "overall": summarise(rows),
        "by_class": {
            c: summarise([r for r in rows if r["class"] == c])
            for c in sorted({r["class"] for r in rows})
        },
        "questions": rows,
    }


async def evaluate(
    reader: BrainReader,
    access: Access,
    questions: Sequence[Question],
    config: str,
    compare: str | None = None,
    repeat: int = 1,
) -> dict[str, Any]:
    rows = await run_config(reader, access, questions, config, repeat)
    draft = sum(q.labelled_by == DRAFT for q in questions)
    report: dict[str, Any] = {
        "labels": "DRAFT LABELS: not usable for any decision" if draft else "reviewed",
        "draft_questions": draft,
        "skipped_no_labels": [q.id for q in questions if not any(q.grades.values())],
        "k": metrics.K,
        "vector_enabled": reader.vector_enabled,
        "domains": "all" if access.all_domains else list(access.domains),
        "configs": {config: _section(rows)},
    }
    if compare:
        other = await run_config(reader, access, questions, compare, repeat)
        report["configs"][compare] = _section(other)
        if rows:
            report["comparison"] = {
                "what": f"nDCG@{metrics.K}, {compare} minus {config}",
                "resamples": metrics.RESAMPLES,
                "seed": metrics.SEED,
                **metrics.paired_bootstrap([r["ndcg"] for r in rows], [r["ndcg"] for r in other]),
            }
    return report


def table(report: dict[str, Any]) -> str:
    lines = [str(report["labels"]), f"{'config':<8} {'class':<13} {'n':>3} {'nDCG@8':>7} {'Recall@8':>8} {'tokens':>7} {'empty':>5} {'p50 ms':>7} {'p95 ms':>7}"]  # fmt: skip
    for name, sec in report["configs"].items():
        for cls, s in [("all", sec["overall"]), *sec["by_class"].items()]:
            if s["questions"]:
                lines.append(f"{name:<8} {cls:<13} {s['questions']:>3} {s['ndcg']:>7.3f} {s['recall']:>8.3f} {s['tokens']:>7.0f} {s['empty']:>5} {s['p50_ms']:>7.1f} {s['p95_ms']:>7.1f}")  # fmt: skip
    if c := report.get("comparison"):
        lines.append(f"{c['what']}: {c['mean_diff']:+.3f} (95% CI {c['ci95_low']:+.3f} to {c['ci95_high']:+.3f})")  # fmt: skip
    if report["skipped_no_labels"]:
        lines.append(f"skipped (no labels): {len(report['skipped_no_labels'])}")
    if not report["vector_enabled"] and "hybrid" in report["configs"]:
        lines.append("embeddings are off: `hybrid` ran as text search")
    return "\n".join(lines) + "\n"
