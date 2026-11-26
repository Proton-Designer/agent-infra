"""The question file (YAML). The real one names Ayman's notes, so it lives in data/brain-eval/ (gitignored), never in git."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

CLASSES = ("entity", "theme", "dependency", "supersession", "bridge", "temporal")
DRAFT = "draft"
MAX_QUERY = 300  # what search_notes accepts


@dataclass(frozen=True)
class Question:
    id: str
    cls: str
    query: str
    grades: dict[str, float]  # drive_id -> relevance grade
    labelled_by: str


def _grades(raw: Any, qid: str) -> dict[str, float]:
    """`relevant` is a list of ids (grade 1 each) or a mapping id -> grade."""
    if raw is None:
        return {}
    if isinstance(raw, list) and all(isinstance(i, str) for i in raw):
        return {i: 1.0 for i in raw}
    if isinstance(raw, dict) and all(
        isinstance(k, str) and isinstance(v, int | float) and v >= 0 for k, v in raw.items()
    ):
        return {k: float(v) for k, v in raw.items()}
    raise ValueError(f"{qid}: relevant must be a list of ids or a mapping id -> grade")


def load(path: Path) -> list[Question]:
    doc = yaml.safe_load(path.read_text())
    if not isinstance(doc, dict) or not isinstance(doc.get("questions"), list):
        raise ValueError("expected a mapping with a `questions` list")
    out: dict[str, Question] = {}
    for i, q in enumerate(doc["questions"], 1):
        if not isinstance(q, dict) or not isinstance(q.get("id"), str):
            raise ValueError(f"question {i}: needs a text id")
        qid, query = q["id"], q.get("query")
        if qid in out:
            raise ValueError(f"{qid}: duplicate id")
        if q.get("class") not in CLASSES:
            raise ValueError(f"{qid}: class must be one of {', '.join(CLASSES)}")
        if not isinstance(query, str) or not 0 < len(query.strip()) <= MAX_QUERY:
            raise ValueError(f"{qid}: query must be 1..{MAX_QUERY} characters")
        by = str(q.get("labelled_by") or doc.get("labelled_by") or DRAFT)
        out[qid] = Question(qid, q["class"], query.strip(), _grades(q.get("relevant"), qid), by)
    return list(out.values())
