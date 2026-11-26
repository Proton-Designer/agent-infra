"""The ONE definition of a character a person cannot see (TASK-245b): used by the Brain write guard (nothing hidden goes into a
note) and by the agent name rules (nothing hidden makes one name read as another). Defined by Unicode category, not a hand list.

Invisible = format characters (Cf: zero-width, bidi controls, soft hyphen, word joiner, BOM, ...), the line and paragraph
separators (Zl, Zp), the Hangul fillers (letters that draw nothing) and the whole TAG block (text a model reads and a person
does not, assigned or not).

In running TEXT (a note, a ledger line) a joiner is ordinary typing in two places only: `joins` says where. Names allow none."""

from __future__ import annotations

import unicodedata

_HANGUL_FILLERS = frozenset("\u115f\u1160\u3164\uffa0")
# Cf by category but DRAWN: Arabic and Syriac number / verse signs (ordinary in Urdu and Quran text)
_DRAWN = frozenset(
    "\u0600\u0601\u0602\u0603\u0604\u0605\u06dd\u070f\u0890\u0891\u08e2\U000110bd\U000110cd"
)
# the characters that reorder what is shown
BIDI = frozenset("\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")


def is_invisible(ch: str) -> bool:
    if ch in _HANGUL_FILLERS or 0xE0000 <= ord(ch) <= 0xE007F:
        return True
    return unicodedata.category(ch) in ("Cf", "Zl", "Zp") and ch not in _DRAWN


JOINERS = frozenset("\u200c\u200d")  # ZWNJ, ZWJ
_ARABIC = ((0x0600, 0x06FF), (0x0750, 0x077F), (0x08A0, 0x08FF), (0xFB50, 0xFDFF), (0xFE70, 0xFEFC))
# what may stand between an emoji and the joiner after it: the emoji-style selector and the skin tones
_EMOJI_TAIL = frozenset(["\ufe0f", *map(chr, range(0x1F3FB, 0x1F400))])


def _arabic(ch: str) -> bool:
    """An Arabic-script letter or the mark on one."""
    return any(a <= ord(ch) <= b for a, b in _ARABIC) and unicodedata.category(ch)[0] in "LM"


def _emoji(ch: str) -> bool:
    o = ord(ch)
    return (o >= 0x1F000 or 0x2300 <= o <= 0x2BFF) and unicodedata.category(ch) == "So"


def joins(text: str, i: int) -> bool:
    """Is text[i] a joiner doing its ordinary job: ZWNJ or ZWJ between two Arabic-script letters (Urdu and Persian spelling), or
    ZWJ between two emoji (a family, a flag, a profession)?"""
    if text[i] not in JOINERS or not 0 < i < len(text) - 1:
        return False
    if _arabic(text[i - 1]) and _arabic(text[i + 1]):
        return True
    if text[i] != "\u200d" or not _emoji(text[i + 1]):
        return False
    j = i - 1
    while j > 0 and text[j] in _EMOJI_TAIL:
        j -= 1
    return _emoji(text[j])
