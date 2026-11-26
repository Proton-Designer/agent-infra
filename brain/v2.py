"""Indexer v2 helpers (TASK-218, BRAIN_INDEXER_V2=1): strict frontmatter, v2 fields and lint, alias keys, change hashes and the
fail-closed checks for a note whose frontmatter does not parse. Pure functions; nothing here stores text."""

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
HEAD_CHARS = 16 * 1024
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_NULLS = ("", "~", "null", "Null", "NULL")
_BLOCK = re.compile(r"\A---[ \t]*\n(.*?)\n---[ \t]*(?:\n|\Z)", re.DOTALL)
# deliberately wide: anything near the top that looks like it was meant to make the note private
_MAYBE_PRIVATE = re.compile(
    r"visib\w*[\s\S]{0,60}priv|^\s*private\s*[:=]", re.IGNORECASE | re.MULTILINE
)
_DOMAIN_LINE = re.compile(r"^\s*domain\b\s*[:=]?(.*)$", re.IGNORECASE | re.MULTILINE)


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


def hashes(text: str) -> tuple[str, str]:
    """(frontmatter hash, body hash) of a note's text, line endings and BOM aside."""
    text = text.lstrip("﻿").replace("\r\n", "\n").replace("\r", "\n")
    m = _BLOCK.match(text)
    front, body = (m.group(1), text[m.end() :]) if m else ("", text)
    return tuple(hashlib.sha256(part.encode()).hexdigest() for part in (front, body.strip("\n")))  # type: ignore[return-value]


def frontmatter_region(text: str) -> str:
    """The frontmatter block; when it is not closed, the head of the file."""
    text = text.lstrip("﻿").replace("\r\n", "\n").replace("\r", "\n")[:HEAD_CHARS]
    m = _BLOCK.match(text)
    return m.group(1) if m else text


def might_be_private(text: str) -> bool:
    return bool(_MAYBE_PRIVATE.search(unicodedata.normalize("NFKC", frontmatter_region(text))))


def declared_domains(text: str) -> list[str]:
    """Every value a `domain` line near the top might declare, readable YAML or not."""
    found = _DOMAIN_LINE.findall(frontmatter_region(text))
    return [v.strip().strip("\"'").strip() for v in found]
