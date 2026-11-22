"""Make invisible characters visible. Bidi controls, zero-width characters and Unicode tag characters can hide an
instruction from the person reading a page while agents still read it; the console prints them as [hidden U+XXXX]."""

from __future__ import annotations

import re

_HIDDEN = re.compile("[­​-‏‪-‮⁠-⁤⁦-⁩﻿\U000e0000-\U000e007f]")


def reveal(text: str | None) -> str:
    if not text:
        return text or ""
    return _HIDDEN.sub(lambda m: f"[hidden U+{ord(m.group()):04X}]", text)
