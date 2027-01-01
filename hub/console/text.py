"""Make invisible characters visible. Bidi controls, zero-width characters and Unicode tag characters can hide an
instruction from the person reading a page while agents still read it; the console prints them as [hidden U+XXXX]."""

from __future__ import annotations

import re

_HIDDEN = re.compile("[­​-‏‪-‮⁠-⁤⁦-⁩﻿\U000e0000-\U000e007f]")


def reveal(text: str | None) -> str:
    if not text:
        return text or ""
    return _HIDDEN.sub(lambda m: f"[hidden U+{ord(m.group()):04X}]", text)


# For one cut line of plain text, where Markdown marks would show as typed. Strip FIRST, cut after: a mark cut in half would stay.
# `__` stays (names use it), and so does what only looks like a mark: 2*3, 2**10, a lone *. fmt.js `plain` is the same in the browser.
_FENCE = re.compile(r"^[ \t]*```[\w+-]*[ \t]*$", re.MULTILINE)
_CODE = re.compile(r"`([^`\n]+)`")  # what is inside stays as it is
_LINK = re.compile(
    r"!?\[([^\[\]\n]*)\]\((?:https?://|mailto:|/|#)(?:[^()\s]|\([^()\s]*\))*\)"
)  # its words stay
_HALF_LINK = re.compile(
    r"!?\[([^\[\]\n]+)\]\((?:https?://|mailto:)[^()\s]*(?=…|$)", re.MULTILINE
)  # cut by whoever sent it
_STRUCK = re.compile(r"~~(?=\S)([^\n]+?)(?<=\S)~~")
_BOLD = re.compile(r"(?<![\w*])\*\*(?=[^\s*])([^\n]*?[^\s*])\*\*(?!\*)")
# then a half of a pair, the backticks left over, and headings
MARKS = re.compile(r"(?<![\w*])\*\*(?=[^\s*])|(?<=[^\s*])\*\*(?![\w*])|`+|^[ \t]*#{1,6}[ \t]+", re.MULTILINE)  # fmt: skip
_KEPT = re.compile("\ue000(\\d+)\ue001")


def unmarked(text: str) -> str:
    """The words without the marks; the text itself when nothing but marks would be left."""
    kept: list[str] = []

    def keep(m: re.Match[str]) -> str:
        kept.append(m.group(1))
        return f"\ue000{len(kept) - 1}\ue001"

    out = _CODE.sub(keep, _FENCE.sub("", text))
    for pattern in (_LINK, _HALF_LINK, _STRUCK, _BOLD):
        out = pattern.sub(r"\1", out)
    out = MARKS.sub("", out)
    out = _KEPT.sub(lambda m: kept[int(m[1])] if int(m[1]) < len(kept) else m[0], out)
    return out if out.strip() else text


def oneline(text: str | None, n: int) -> str:
    """The start of a message as one line: plain words, hidden characters shown, cut to n characters."""
    t = reveal(" ".join(unmarked(text or "").split()))
    return t if len(t) <= n else t[: n - 1] + "…"


_CTRL = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def clean(s: object, n: int) -> str:
    """Untrusted text for a table cell: control characters dropped, whitespace collapsed, hidden characters shown
    as [hidden U+XXXX] (see `reveal`), then truncated to n characters."""
    t = reveal(" ".join(_CTRL.sub("", str(s if s is not None else "")).split()))
    return t if len(t) <= n else t[: n - 1] + "…"
