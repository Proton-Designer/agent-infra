"""Ask every question through the reader brain-mcp uses (in-process) and score the rankings.

The report holds question ids, classes and numbers only: no query text, note ids or titles, so it can be kept with the audit."""

from __future__ import annotations

from collections.abc import Sequence
from statistics import fmean
from typing import Any

from brain import search
from brain.eval import metrics
from brain.eval.questions import DRAFT, Question
from brain.mcp.access import Access, from_introspection
from brain.mcp.reader import BrainReader
from brain.mcp.tools import wrap
from brain.usage import estimate_tokens

# v1 = text only; hybrid = what search_notes does by default; v2 = BRAIN_SEARCH=hybrid (brain/search.py, no usage prior)
CONFIGS = {"v1": "text", "hybrid": "hybrid", "v2": "hybrid"}


def caller(domains: Sequence[str] = ()) -> Access:
    """Whose eyes: the owner (default), or an agent holding only these domain grants. Same rules as a real token."""
    scopes = [f"brain:read:{d}" for d in domains] or ["brain:read"]
    access = from_introspection({"agent_id": "brain-eval", "tier": "owner" if not domains else "external", "scopes": scopes})  # fmt: skip
    if access is None:
        raise ValueError("these domains grant nothing")
    return access


async def run_config(
    reader: BrainReader, access: Access, questions: Sequence[Question], config: str
) -> list[dict[str, Any]]:
    mode = CONFIGS[config]
    rows = []
    for q in questions:
        if not any(q.grades.values()):
            continue  # nothing to score against (counted as skipped in the report)
        if config == "v2":
            hits = await search.search(reader, access, q.query, metrics.K, None, [], mode)
            hits = [{k: v for k, v in h.items() if k != "matched_by"} for h in hits]
        else:
            hits = await reader.search(access, q.query, metrics.K, None, [], mode)
        ranked = [h["drive_id"] for h in hits]
        rows.append({
            "id": q.id,
            "class": q.cls,
            "ndcg": metrics.ndcg_at_k(ranked, q.grades),
            "recall": metrics.recall_at_k(ranked, q.grades),
            "tokens": estimate_tokens(wrap(results=hits)),
            "results": len(ranked),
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
    }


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
) -> dict[str, Any]:
    rows = await run_config(reader, access, questions, config)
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
        other = await run_config(reader, access, questions, compare)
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
    lines = [str(report["labels"]), f"{'config':<8} {'class':<13} {'n':>3} {'nDCG@8':>7} {'Recall@8':>8} {'tokens':>7} {'empty':>5}"]  # fmt: skip
    for name, sec in report["configs"].items():
        for cls, s in [("all", sec["overall"]), *sec["by_class"].items()]:
            if s["questions"]:
                lines.append(f"{name:<8} {cls:<13} {s['questions']:>3} {s['ndcg']:>7.3f} {s['recall']:>8.3f} {s['tokens']:>7.0f} {s['empty']:>5}")  # fmt: skip
    if c := report.get("comparison"):
        lines.append(f"{c['what']}: {c['mean_diff']:+.3f} (95% CI {c['ci95_low']:+.3f} to {c['ci95_high']:+.3f})")  # fmt: skip
    if report["skipped_no_labels"]:
        lines.append(f"skipped (no labels): {len(report['skipped_no_labels'])}")
    if not report["vector_enabled"] and "hybrid" in report["configs"]:
        lines.append("embeddings are off: `hybrid` ran as text search")
    return "\n".join(lines) + "\n"
