"""Make invisible characters visible. Bidi controls, zero-width characters and Unicode tag characters can hide an
instruction from the person reading a page while agents still read it; the console prints them as [hidden U+XXXX]."""

from __future__ import annotations

import re

_HIDDEN = re.compile("[­​-‏‪-‮⁠-⁤⁦-⁩﻿\U000e0000-\U000e007f]")


def reveal(text: str | None) -> str:
    if not text:
        return text or ""
    return _HIDDEN.sub(lambda m: f"[hidden U+{ord(m.group()):04X}]", text)


_CTRL = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def clean(s: object, n: int) -> str:
    """Untrusted text for a table cell: control characters dropped, whitespace collapsed, hidden characters shown
    as [hidden U+XXXX] (see `reveal`), then truncated to n characters."""
    t = reveal(" ".join(_CTRL.sub("", str(s if s is not None else "")).split()))
    return t if len(t) <= n else t[: n - 1] + "…"
