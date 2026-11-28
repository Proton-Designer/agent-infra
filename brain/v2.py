"""Indexer v2 helpers (TASK-218, BRAIN_INDEXER_V2=1): strict frontmatter, v2 fields and lint, alias keys, change hashes and the
check for a frontmatter that does not close. Pure functions; nothing here stores text."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from typing import Any

import yaml
from yaml.composer import ComposerError

STATUSES = ("active", "draft", "superseded", "archived", "needs-verification")
MATURITIES = ("draft", "validated", "core")
VOLATILITIES = ("stable", "slow", "volatile")
DEFAULT_VOLATILITY = {"decision": "stable", "architecture": "stable", "person": "stable",
                      "project": "volatile", "status": "volatile", "agent": "volatile", "case": "slow"}  # fmt: skip
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_NULLS = ("", "~", "null", "Null", "NULL")
_BLOCK = re.compile(r"\A---[ \t]*\n(.*?)\n---[ \t]*(?:\n|\Z)", re.DOTALL)


class StrictLoader(yaml.BaseLoader):
    """Every scalar stays the string that was written (no yes/no, date or number coercion); anchors and aliases are refused."""

    def compose_node(self, parent: Any, index: Any) -> Any:
        if self.check_event(yaml.events.AliasEvent) or getattr(self.peek_event(), "anchor", None):
            raise ComposerError(None, None, "anchors and aliases are not allowed", None)
        return super().compose_node(parent, index)


def without_nulls(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: without_nulls(v) for k, v in value.items()}
    if isinstance(value, list):
        return [without_nulls(v) for v in value if v not in _NULLS]
    return None if isinstance(value, str) and value in _NULLS else value


def alias_key(name: str) -> str:
    """NFKC, casefold, punctuation out, whitespace collapsed. A name that is only punctuation keeps its plain form."""
    text = unicodedata.normalize("NFKC", name).casefold()
    plain = "".join(" " if unicodedata.category(c)[0] in "PS" else c for c in text)
    return " ".join(plain.split()) or " ".join(text.split())


def lint(meta: dict[str, Any], note_type: str) -> tuple[dict[str, Any], list[str]]:
    """(v2 fields, warnings). Nothing is required and nothing invalid is kept or guessed."""
    out: dict[str, Any] = {}
    warnings: list[str] = []

    def text(key: str) -> str | None:
        v = meta.get(key)
        return v.strip() if isinstance(v, str) and v.strip() else None

    status = text("status")
    if status and status.casefold() not in STATUSES:
        warnings.append(f"status: not one of {'|'.join(STATUSES)}")
    for key, allowed in (("maturity", MATURITIES), ("volatility", VOLATILITIES)):
        v = text(key)
        if v and v.casefold() in allowed:
            out[key] = v.casefold()
        elif v:
            warnings.append(f"{key}: not one of {'|'.join(allowed)}")
    out.setdefault("volatility", DEFAULT_VOLATILITY.get(note_type))
    for key in ("verified_at", "review_after"):
        v = text(key)
        if v and _DATE.match(v):
            out[key] = v
        elif v:
            warnings.append(f"{key}: not a YYYY-MM-DD date")
    sources = meta.get("sources")
    if sources is not None and not isinstance(sources, list):
        warnings.append("sources: expected a list")
    return out, warnings


# BRAIN-ABSTRACT (BRAIN_ABSTRACT=1): two header fields written by the librarian to give search more to work with. `summary` stays
# whose it was. `abstract_body` is the start of the body hash the abstract was written against (set by brain_write), so a rebuild
# from Drive alone can still tell that the body has changed since.
ABSTRACT_MAX, TOPICS_MAX, TOPIC_MAX, BODY_MARK = 600, 8, 60, 16
_MARK = re.compile(r"^[0-9a-f]{16}$")


def abstract_fields(meta: dict[str, Any]) -> tuple[str, list[str], str, list[str]]:
    """(abstract, topics, body mark, problems). Strict: a field that is not exactly right is left out and named."""
    abstract, topics, problems = "", [], []
    raw = meta.get("abstract")
    if raw is not None:
        text = " ".join(raw.split()) if isinstance(raw, str) else ""
        if text and len(text) <= ABSTRACT_MAX:
            abstract = text
        else:
            problems.append(f"abstract: expected text of 1-{ABSTRACT_MAX} characters")
    raw = meta.get("topics")
    if raw is not None:
        if (
            isinstance(raw, list)
            and len(raw) <= TOPICS_MAX
            and all(isinstance(t, str) and 0 < len(t.strip()) <= TOPIC_MAX for t in raw)
        ):
            topics = list(dict.fromkeys(" ".join(t.split()) for t in raw))
        else:
            problems.append(f"topics: expected a list of at most {TOPICS_MAX} short texts")
    mark = meta.get("abstract_body")
    return abstract, topics, mark if isinstance(mark, str) and _MARK.match(mark) else "", problems


def abstract_lines(head: str) -> tuple[list[str], bool]:
    """(the `abstract`/`topics` key lines of a frontmatter block, in order, whatever their case; is it stamped as ours)."""
    keys = [k.casefold() for k in re.findall(r"(?im)^(abstract|topics)[ \t]*:", head)]
    return keys, bool(
        re.search(r"(?im)^abstract_by[ \t]*:[ \t]*[\"']?librarian[\"']?[ \t]*$", head)
    )


def hashes(text: str) -> tuple[str, str]:
    """(frontmatter hash, body hash) of a note's text, line endings and BOM aside."""
    text = text.lstrip("﻿").replace("\r\n", "\n").replace("\r", "\n")
    m = _BLOCK.match(text)
    front, body = (m.group(1), text[m.end() :]) if m else ("", text)
    return tuple(hashlib.sha256(part.encode()).hexdigest() for part in (front, body.strip("\n")))  # type: ignore[return-value]


def block(head: str) -> str:
    """The closed frontmatter block at the top of `head`, fences included ('' if there is none)."""
    text = head.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    m = _BLOCK.match(text)
    return m.group(0) if m else ""


def unclosed(head: str) -> bool:
    """The text opens a frontmatter block that does not close within what we have."""
    text = head.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    return text.startswith("---") and _BLOCK.match(text) is None
