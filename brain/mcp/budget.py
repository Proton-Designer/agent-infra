"""Capped tool output (TASK-216, BRAIN_BUDGETS=1): pages by an estimate of tokens, never errors for being over, never stores anything.
Sections and headings are read from the note's text as it streams past; nothing about the text is kept."""

from __future__ import annotations

import json
import re
from typing import Any

from brain.usage import estimate_tokens

SEARCH_TOKENS = 600
NEIGHBOR_TOKENS = 400
READ_TOKENS = 1500
READ_CHARS = READ_TOKENS * 4
LIST_TOKENS = 2000  # a page of list_notes / recent_changes / backlinks: about 20 rows
PREVIEW_WORDS = 150
MAX_HEADINGS = 40
HEADING_CHARS = 1200  # of READ_CHARS: the heading list is part of the cap, not on top of it
HIT_KEYS = (
    "drive_id",
    "title",
    "type",
    "domain",
    "status",
    "summary",
    "score",
    "superseded",
    "superseded_by",
    "supersedes",
    "stale",
)
# a listed note also says where and when (the console links it by web_url) and its tags (the librarian sorts by them)
LIST_KEYS = (
    *(k for k in HIT_KEYS if k != "score"),
    "path",
    "modified_time",
    "web_url",
    "relation",
    "tags",
)
STALE_NOTE = "stale = past its review date or marked needs-verification: open the source if this does not answer it"
_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_FENCE = re.compile(r"^\s*(```|~~~)")


def search(
    rows: list[dict[str, Any]],
    offset: int,
    budget: int = SEARCH_TOKENS,
    keys: tuple[str, ...] = HIT_KEYS,
) -> tuple[list[dict[str, Any]], str | None]:
    """(hits that fit from `offset`, the "N more" line). At least one hit when any is left."""
    hits: list[dict[str, Any]] = []
    used = 0
    for row in rows[offset:]:
        hit: dict[str, Any] = {k: row.get(k) for k in keys if row.get(k) not in (None, False, "")}
        summary, score = hit.get("summary"), hit.get("score")
        if isinstance(summary, str):
            hit["summary"] = summary[:200]
        if isinstance(score, float):
            hit["score"] = round(score, 4)
        cost = estimate_tokens(hit)
        if hits and used + cost > budget:
            break
        hits.append(hit)
        used += cost
    left = len(rows) - offset - len(hits)
    return hits, (f"{left} more; call with offset={offset + len(hits)}" if left > 0 else None)


def neighbors(found: dict[str, Any], budget: int = NEIGHBOR_TOKENS) -> dict[str, Any]:
    nodes, used = [], 0
    for node in found.get("nodes", []):
        small = {k: v for k, v in node.items() if k != "summary" and v not in (None, False, "")}
        cost = estimate_tokens(small)
        if nodes and used + cost > budget:
            break
        nodes.append(small)
        used += cost
    keep = {n["id"] for n in nodes}
    edges = [e for e in found.get("edges", []) if e.get("from") in keep and e.get("to") in keep]
    out: dict[str, Any] = {"nodes": nodes, "edges": edges}
    left = len(found.get("nodes", [])) - len(nodes)
    if left:
        out["more"] = f"{left} more not shown"
    return out


def headings(text: str) -> list[tuple[int, str, int]]:
    """(level, title, character offset) of every Markdown heading outside code fences."""
    out, fenced, at = [], False, 0
    for line in text.splitlines(keepends=True):
        if _FENCE.match(line):
            fenced = not fenced
        elif not fenced and (m := _HEADING.match(line.rstrip("\r\n"))):
            out.append((len(m[1]), m[2], at))
        at += len(line)
    return out


def section(text: str, name: str) -> str | None:
    """The heading called `name` (case-insensitive) with everything under it."""
    found = headings(text)
    want = name.strip().lstrip("#").strip().casefold()
    for i, (level, title, start) in enumerate(found):
        if title.casefold() == want:
            end = next((s for lv, _, s in found[i + 1 :] if lv <= level), len(text))
            return text[start:end]
    return None


def page(text: str, offset: int, room: int = READ_CHARS) -> tuple[str, str | None]:
    chunk = text[offset : offset + room]
    end = offset + len(chunk)
    return chunk, (f"truncated, call with offset={end}" if end < len(text) else None)


def listed(text: str) -> tuple[list[str], int]:
    """(heading list inside its share of the cap, characters left for content)."""
    every = [f"{'#' * lv} {t}"[:120] for lv, t, _ in headings(text)]
    titles: list[str] = []
    for title in every[:MAX_HEADINGS]:
        if len(json.dumps([*titles, title], ensure_ascii=False)) > HEADING_CHARS:
            break
        titles.append(title)
    if len(every) > len(titles):
        titles.append(
            f"{len(every) - len(titles)} more headings, call with section=<heading> or offset="
        )
    return titles, READ_CHARS - len(json.dumps(titles, ensure_ascii=False)) - 4


def preview(text: str, room: int = READ_CHARS) -> str:
    """Frontmatter and about the first 150 words."""
    front, body = "", text
    if text.startswith("---\n"):
        stop = text.find("\n---", 4)
        if stop != -1:
            front, body = text[: stop + 4] + "\n", text[stop + 4 :].lstrip("\n")
    words = list(re.finditer(r"\S+", body))
    cut = body[: words[PREVIEW_WORDS - 1].end()] + " …" if len(words) > PREVIEW_WORDS else body
    return (front + cut)[:room]


def read(text: str, want: str | None, full: bool, offset: int) -> dict[str, Any]:
    """The `content` fields of a budgeted read_note."""
    titles, room = listed(text)
    if want is not None:
        part = section(text, want)
        if part is None:
            return {
                "view": "section",
                "content": "",
                "more": "no such heading; see headings",
                "headings": titles,
            }
        content, more = page(part, offset, room)
        return {"view": "section", "content": content, "more": more, "headings": titles}
    if full or offset:
        content, more = page(text, offset, room)
        return {"view": "full", "content": content, "more": more, "headings": titles}
    content = preview(text, room)
    more = (
        None
        if content.strip() == text.strip()
        else "preview only: call with section=<heading> or full=true"
    )
    return {"view": "preview", "content": content, "more": more, "headings": titles}
