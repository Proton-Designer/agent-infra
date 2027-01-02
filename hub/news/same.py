"""Are two headlines the same story? By their words only: a model is never asked, and what it answers is checked with this too."""

from __future__ import annotations

import re

_PLAIN = frozenset(
    "a about an and are as at be been but by can for from has have how in into is it its may more new not now of on or our out over says "
    "say that the their this to up using via was we what when who why will with you your ai model models agent agents llm llms "
    "tool tools company companies first just introducing launches launch announces released release releases today year years".split()
)
_COUNT = frozenset("top best worst least most about under between than another within every after before last next only roughly nearly almost some and day days part chapter episode page week season".split())  # fmt: skip
_VERSION = re.compile(r"([a-z]{2,})[\s-]?v?(\d{1,3}(?:\.\d+)*)(?![\d%])")


def _words(text: str) -> set[str]:
    found = {w.strip(".-") for w in re.findall(r"[a-z0-9][a-z0-9.-]*", text.lower())}
    return {w for w in found - _PLAIN if w and not w.isdigit()}


def _products(text: str) -> set[str]:
    """ "GPT-6" and "gpt 6" are one; "in 3 days" is none."""
    return {
        f"{name}{number}"
        for name, number in _VERSION.findall(text.lower())
        if name not in _PLAIN | _COUNT
    }


def same_story(a: str, b: str, *, product: bool = True) -> bool:
    """`product`: naming the same version of something is enough (two headlines of one day)."""
    if product and _products(a) & _products(b):
        return True
    x, y = _words(a), _words(b)
    shared = len(x & y)
    return shared >= 3 and shared * 2 >= min(len(x), len(y))
