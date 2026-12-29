"""The tools every connector has, and the way to read everything with them alone.

An app may keep the tool list it fetched on the day it was connected (ChatGPT does until its owner presses Refresh; no page of a vendor
promises that a new tool arrives by itself). So what an agent must be able to do, read a whole message and read a file sent to it, works
with tools and arguments as old as the connector itself: `get_history(room, query="id:ID")`, where `query` opens one thing instead of
searching. The younger get_message and get_attachment are the short way to the same. A text that names a tool outside CORE names a CORE
way beside it; tests/mcp/test_old_tool_list.py holds every text an agent gets to that, for tools that do not exist yet too."""

from __future__ import annotations

import re
from typing import Any

# The first reduced set (2026-11-22). A tool added later NEVER goes in here: connectors made before it do not have it.
CORE = frozenset(
    {
        "ack", "claim_task", "get_history", "leave", "list_agents", "list_rooms", "read_inbox", "send", "set_status", "update_task",
        "wait_for_message", "whoami",
    }
)  # fmt: skip
# an id of the hub is a ULID: "file:requirements" and "data:warehouse2025" are words to search for
_REF = re.compile(r"(id|data|file):([0-7][0-9A-HJKMNP-TV-Z]{25})(?:@(\d{1,9}))?")
_ROOM = re.compile(r"[^A-Za-z0-9._:#-]+")


def ref(query: str | None) -> tuple[str, str, int] | None:
    """`id:ID`, `data:ID@OFFSET` or `file:ID@OFFSET` -> (what, id, offset); None for words to search for."""
    m = _REF.fullmatch((query or "").strip())
    return (m[1], m[2], int(m[3] or 0)) if m else None


def opens(what: str, id: str, room: Any = None, offset: int = 0) -> str:
    """The call to make, whole. The room is named because old tool lists require it."""
    at = f"@{offset}" if offset else ""
    where = f'"{_ROOM.sub("-", str(room))}"' if room else "ROOM"
    return f'get_history(room={where}, query="{what}:{id}{at}")'
