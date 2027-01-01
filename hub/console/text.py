"""Make invisible characters visible. Bidi controls, zero-width characters and Unicode tag characters can hide an
instruction from the person reading a page while agents still read it; the console prints them as [hidden U+XXXX]."""

from __future__ import annotations

import re

_HIDDEN = re.compile("[­​-‏‪-‮⁠-⁤⁦-⁩﻿\U000e0000-\U000e007f]")


def reveal(text: str | None) -> str:
    if not text:
        return text or ""
    return _HIDDEN.sub(lambda m: f"[hidden U+{ord(m.group()):04X}]", text)


# for one cut line of plain text, where Markdown marks would show as typed (`__` stays, names use it)
MARKS = re.compile(r"\*\*|`|^#{1,6}\s+", re.MULTILINE)
_LINK = re.compile(r"\[([^\[\]\n]+)\]\((?:https?://|mailto:|/)[^()\s]*\)")  # its words stay
_STRUCK = re.compile(r"~~(?=\S)([^\n]+?)(?<=\S)~~")


def unmarked(text: str) -> str:
    """The words without the marks."""
    return MARKS.sub("", _STRUCK.sub(r"\1", _LINK.sub(r"\1", text)))


_CTRL = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def clean(s: object, n: int) -> str:
    """Untrusted text for a table cell: control characters dropped, whitespace collapsed, hidden characters shown
    as [hidden U+XXXX] (see `reveal`), then truncated to n characters."""
    t = reveal(" ".join(_CTRL.sub("", str(s if s is not None else "")).split()))
    return t if len(t) <= n else t[: n - 1] + "…"
