"""W2-7 (Brain 2.3), BRAIN_ACE=1: delta updates for playbook notes (`type: playbook`). The one operation ADDS bullets.

Nothing is ever rewritten or removed: the new text is the old text with lines inserted. A bullet whose exact text is already a
bullet of the note is merged into it (not written twice). Deterministic, no model."""

from __future__ import annotations

import os
import re

from brain import v2

PLAYBOOK = "playbook"
OP = "add_bullets"
MAX_BULLETS = 20
MAX_BULLET_CHARS = 500
_BULLET = re.compile(r"^(\s*)([-*+])[ \t]+(.*?)\s*$")
_HEADING = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$")
_FENCE = re.compile(r"^\s*(```|~~~)")


class AceError(ValueError):
    """A request that cannot be applied (the message holds no note text)."""


def enabled() -> bool:
    return os.environ.get("BRAIN_ACE", "") in ("1", "true", "on")


def check(section: object, bullets: object) -> tuple[str, list[str]]:
    """(section, bullets) in the stored shape: one line each, the text of a bullet without its marker."""
    if not isinstance(section, str) or len(section) > 200 or "\n" in section or "\r" in section:
        raise AceError('section: a heading of the note, or "" for the end of it')
    if not isinstance(bullets, list) or not 1 <= len(bullets) <= MAX_BULLETS:
        raise AceError(f"bullets: a list of 1-{MAX_BULLETS} texts")
    out: list[str] = []
    for b in bullets:
        if not isinstance(b, str) or not b.strip() or len(b) > MAX_BULLET_CHARS:
            raise AceError(f"each bullet: 1-{MAX_BULLET_CHARS} characters")
        text = b.strip()
        # one line, and nothing that is more than a bullet's words (a marker, a heading, a fence, a header rule)
        if (
            len(text.splitlines()) != 1
            or _BULLET.match(text)
            or text.startswith(("#", "```", "~~~", "---"))
        ):
            raise AceError(
                "each bullet: plain words on one line, without a list marker, heading or fence"
            )
        out.append(text)
    return section.strip().lstrip("#").strip(), out


def add_bullets(text: str, section: str, bullets: list[str]) -> tuple[str, int]:
    """(new text, how many were written). The result is `text` with whole lines inserted, or `text` itself."""
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines(keepends=True)
    plain = [ln.rstrip("\r\n") for ln in lines]
    body = len(v2.block(text).splitlines()) if v2.block(text) else 0

    fenced, inside = False, []
    for line in plain:
        mark = bool(_FENCE.match(line))
        inside.append(fenced or mark)
        fenced ^= mark
    have = {
        m[3]
        for i, ln in enumerate(plain)
        if i >= body and not inside[i] and (m := _BULLET.match(ln))
    }
    new = [b for b in dict.fromkeys(bullets) if b not in have]
    if not new:
        return text, 0

    headings = [
        (i, m[2]) for i, ln in enumerate(plain) if i >= body and not inside[i] and (m := _HEADING.match(ln))
    ]  # fmt: skip
    if section:
        found = [i for i, title in headings if title.casefold() == section.casefold()]
        if len(found) != 1:
            raise AceError("no such section" if not found else "two sections have that name")
        start = found[0] + 1
        end = next(
            (i for i, _ in headings if i >= start), len(plain)
        )  # before any heading, its own sub-sections too
    else:
        if fenced:
            raise AceError("the note ends inside a code block")
        start, end = body, len(plain)

    filled = [i for i in range(start, end) if plain[i].strip()]
    after = filled[-1] + 1 if filled else start
    if (
        filled
        and inside[filled[-1]]
        and sum(bool(_FENCE.match(plain[i])) for i in range(after)) % 2
    ):
        raise AceError("that section ends inside a code block")
    marks = [m for i in range(start, end) if not inside[i] and (m := _BULLET.match(plain[i]))]
    indent, marker = (marks[-1][1], marks[-1][2]) if marks else ("", "-")
    if marks:  # at the list's own level, not a nested one
        indent, marker = min(((m[1], m[2]) for m in marks), key=lambda p: len(p[0]))
    added = [f"{indent}{marker} {b}{newline}" for b in new]
    last_is_list = bool(filled) and (
        bool(_BULLET.match(plain[filled[-1]]))
        or (bool(marks) and plain[filled[-1]][:1] in (" ", "\t"))
    )
    if filled and not last_is_list:
        added.insert(0, newline)  # a paragraph, fence or heading before: start the list on its own
    head = lines[:after]
    if head and not head[-1].endswith(("\n", "\r")):
        head[-1] += newline
    tail = lines[after:]
    if tail and tail[0].strip() and _HEADING.match(tail[0].rstrip("\r\n")):
        added.append(newline)
    return "".join([*head, *added, *tail]), len(new)
