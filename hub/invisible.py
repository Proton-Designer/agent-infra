"""The ONE definition of a character a person cannot see (TASK-245b): used by the Brain write guard (nothing hidden goes into a
note) and by the agent name rules (nothing hidden makes one name read as another). Defined by Unicode category, not a hand list.

Invisible = format characters (Cf: zero-width, bidi controls, soft hyphen, word joiner, BOM, ...), the line and paragraph
separators (Zl, Zp), the Hangul fillers (letters that draw nothing) and the whole TAG block (text a model reads and a person
does not, assigned or not)."""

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
