"""W2-7 (Brain 2.3), BRAIN_ACE=1: delta updates for playbook notes (`type: playbook`). The one operation ADDS bullets.

Nothing is ever rewritten or removed: the new text is the old text with lines inserted. A bullet whose exact text is already a
bullet of the note is merged into it (not written twice). Deterministic, no model."""

from __future__ import annotations

import os
import re
from typing import Any

from markdown_it import MarkdownIt

from brain import v2

PLAYBOOK = "playbook"
OP = "add_bullets"
MAX_BULLETS = 20
MAX_BULLET_CHARS = 500
_BULLET = re.compile(r"^(\s*)([-*+])[ \t]+(.*?)\s*$")
_LINE = re.compile(
    r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+$"
)  # the line ends a Markdown parser knows, no others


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


_COMMENTS = (
    ("%%", "%%"),
    ("<!--", "-->"),
)  # Obsidian's, and HTML's (also opened in the middle of a paragraph)
_CODE_SPAN = re.compile(r"(`+)(?:(?!\1).)+?\1")


def _visible(body: str) -> str:
    """The body with everything a reader does not see in a comment turned into spaces, line for line, so that no heading or
    list in a comment is taken for one. Marks inside code blocks and code spans are text. An unclosed comment hides the rest."""
    lines = _LINE.findall(body)
    code = {
        i
        for t in MarkdownIt("commonmark").parse(body)
        if t.type in ("fence", "code_block") and t.map
        for i in range(*t.map)
    }
    out: list[str] = []
    closing = ""  # the mark that ends the comment we are in
    for number, line in enumerate(lines):
        if not closing and number in code:
            out.append(line)
            continue
        end = len(line.rstrip("\r\n"))
        spans = [] if closing else [m.span() for m in _CODE_SPAN.finditer(line[:end])]
        chars, i = list(line), 0
        while i < end:
            if closing:
                if line.startswith(closing, i):
                    chars[i : i + len(closing)] = " " * len(closing)
                    i, closing = i + len(closing), ""
                    continue
                chars[i] = " "
                i += 1
                continue
            inside = next((b for a, b in spans if a <= i < b), 0)
            if inside:
                i = inside
                continue
            opened = next(((o, c) for o, c in _COMMENTS if line.startswith(o, i)), None)
            if opened:
                chars[i : i + len(opened[0])] = " " * len(opened[0])
                i, closing = i + len(opened[0]), opened[1]
                continue
            i += 1
        out.append("".join(chars))
    return "".join(out)


def _parse(body: str) -> list[Any]:
    """CommonMark block tokens, each with the lines it covers. What a heading, a list, a code block or a comment is, is the
    parser's to say: no line rules of our own."""
    return MarkdownIt("commonmark").parse(_visible(body))


def _headings(tokens: list[Any]) -> list[tuple[int, int, str]]:
    """(first line, line after, title) of every heading of the note itself (not one quoted or inside a list)."""
    return [
        (t.map[0], t.map[1], tokens[i + 1].content.strip())
        for i, t in enumerate(tokens)
        if t.type == "heading_open" and t.level == 0
    ]  # fmt: skip


def _range(tokens: list[Any], section: str, total: int) -> tuple[int, int]:
    """The lines of `section` (up to the next heading of any level), or of the whole body for ""."""
    if not section:
        return 0, total
    heads = _headings(tokens)
    found = [h for h in heads if h[2].casefold() == section.casefold()]
    if len(found) != 1:
        raise AceError("no such section" if not found else "two sections have that name")
    start = found[0][1]
    return start, next((first for first, _, _ in heads if first >= start), total)


def _items(tokens: list[Any], start: int, end: int, *, top_bullets: bool = False) -> list[str]:
    """The text of the list items in those lines; `top_bullets`: only of bullet lists that are not inside anything."""
    out: list[str] = []
    inside = False
    for i, t in enumerate(tokens):
        if t.level == 0 and t.type.endswith("_list_open"):
            inside = t.type == "bullet_list_open"
        if t.type != "list_item_open" or t.map is None or not start <= t.map[0] < end:
            continue
        if top_bullets and not (inside and t.level == 1):
            continue
        j = next(
            (
                j
                for j in range(i + 1, len(tokens))
                if tokens[j].type in ("inline", "list_item_close")
            ),
            None,
        )
        if j is not None and tokens[j].type == "inline":
            out.append(tokens[j].content.strip())
    return out


def add_bullets(text: str, section: str, bullets: list[str]) -> tuple[str, int]:
    """(new text, how many were written). The result is `text` with whole lines inserted, or `text` itself. It is read back
    with the same parser: unless every added bullet is then a bullet of that section, nothing is written."""
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = _LINE.findall(text)
    block = v2.block(text)
    skip = block.count("\n") + (0 if not block or block.endswith("\n") else 1)
    body = "".join(lines[skip:])
    tokens = _parse(body)
    total = len(lines) - skip
    start, end = _range(tokens, section, total)
    have = set(_items(tokens, start, end))
    new = [b for b in dict.fromkeys(bullets) if b not in have]
    if not new:
        return text, 0

    plain = [ln.rstrip("\r\n") for ln in _LINE.findall(_visible(body))]
    blocks = [t for t in tokens if t.level == 0 and t.map is not None and start <= t.map[0] < end]
    last = blocks[-1] if blocks else None
    filled = [i for i in range(start, end) if plain[i].strip()]
    after = filled[-1] + 1 if filled else start
    marker, indent = "-", ""
    joins = last is not None and last.type == "bullet_list_open"
    if joins:
        assert last is not None and last.map is not None
        m = _BULLET.match(plain[last.map[0]])
        if m:
            indent, marker = m[1], m[2]
    added = [f"{indent}{marker} {b}{newline}" for b in new]
    if filled and not joins:
        added.insert(0, newline)  # after a paragraph, a code block, a heading: its own list
    head = lines[: skip + after]
    if head and not head[-1].endswith(("\n", "\r")):
        head[-1] += newline
    tail = lines[skip + after :]
    if tail and tail[0].strip():
        added.append(newline)
    result = "".join([*head, *added, *tail])

    # read it back: a bullet that landed in code, a comment or another section does not count, and no heading may change
    after_tokens = _parse("".join(_LINE.findall(result)[skip:]))
    total_after = len(_LINE.findall(result)) - skip
    begin, stop = _range(after_tokens, section, total_after)
    landed = _items(after_tokens, begin, stop, top_bullets=True)
    if [h[2] for h in _headings(after_tokens)] != [h[2] for h in _headings(tokens)] or not set(
        new
    ) <= set(landed):
        raise AceError(
            "the bullets would not read as bullets of that section (an open code block or comment?)"
        )
    return result, len(new)
