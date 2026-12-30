"""Words from outside, made plain before anybody reads them: no hidden or control characters, capped."""

from __future__ import annotations

from hub.bridges.mailtext import scrub
from hub.invisible import is_invisible

MAX_TEXT = 8_000  # characters of one message
MAX_LINE = 300


def plain(text: str, limit: int = MAX_TEXT) -> str:
    text = text[: limit * 4].replace("\r\n", "\n").replace("\r", "\n")
    kept = "".join(ch for ch in scrub(text) if not is_invisible(ch))
    return kept.strip()[:limit]


def line(text: str, limit: int = MAX_LINE) -> str:
    return " ".join(plain(text, limit).split())
