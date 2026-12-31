"""Item 30 (~/dev/agent-hub-night/designs/30-company-brain.md): which notes of this brain may be OFFERED to the company brain.

Other people's agents read the company brain, so nothing is offered unless all of these hold, and the answer to any doubt is no:
  - it is under Business;
  - Ayman marked that note: the tag `company`;
  - nothing in its title, summary or tags reads as private or restricted (brain/visibility's words).
What is offered is a pointer (Drive id, title, type, when it changed). No summary, no body, no path, no links.

This decides only. It sends nothing and grants nothing: the company side reads Drive with its own rights. Off unless
BRAIN_COMPANY_LINK is on."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from brain.visibility import sensitive

MARK = "company"
TOP = "business"
OFF = "the company link is off (BRAIN_COMPANY_LINK)"


def offered(note: Mapping[str, Any]) -> bool:
    domain = str(note.get("domain") or "")
    tags = [str(t).casefold() for t in note.get("tags") or []]
    if domain != TOP and not domain.startswith(TOP + "/"):
        return False
    if MARK not in tags:
        return False
    words = [
        str(note.get("title") or ""),
        str(note.get("summary") or ""),
        *(t for t in tags if t != MARK),
    ]
    return bool(note.get("drive_id")) and not sensitive(" ".join(words))


def pointers(notes: Iterable[Mapping[str, Any]]) -> list[dict[str, str]]:
    return sorted(
        (
            {
                "drive_id": str(n["drive_id"]), "title": str(n.get("title") or ""), "type": str(n.get("type") or ""),
                "modified_time": str(n.get("modified_time") or ""),
            }
            for n in notes
            if offered(n)
        ),
        key=lambda p: p["drive_id"],
    )  # fmt: skip
