"""Which earlier corrections are worth showing: those about the same words. Word overlap, no model: it costs nothing, and an old
correction that fits is found again however many came after it."""

from __future__ import annotations

import re

_WORD = re.compile(r"[^\W_]{3,}", re.UNICODE)
_COMMON = frozenset(
    "the and for with that this from have has had was were are not but you your our his her they them their about into out "
    "get got let make need needs want should would could can will just also some any all new one two add fix check look see".split()
)


def words(text: str) -> frozenset[str]:
    """The words that say what a text is about; a plural counts as its singular."""
    found = (w.casefold() for w in _WORD.findall(text))
    return frozenset(w[:-1] if len(w) > 4 and w.endswith("s") else w for w in found) - _COMMON
