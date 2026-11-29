"""EVIDENCE-GATES P3: work that is sent says when it is done, what it may touch and what to return.

The fields are lines of the text itself (`done_when: …`), so no tool gains a parameter and every way of sending (MCP, REST, the
console form) is read the same. What happens on a missing one is the `directive_fields` gate's mode: observe sends it with a
warning, enforce refuses it. The owner is never checked."""

from __future__ import annotations

import re
from typing import Any

from hub.db.conn import Database
from hub.gates import service as gates
from hub.rooms.errors import HubError

REQUIRED = ("done_when", "may_touch", "return_format")
OPTIONAL = ("ruled_out", "refs", "allowed_outcome")  # allowed_outcome always includes blocked
HOW = "add lines `done_when: <command or checkable condition>`, `may_touch: <paths>`, `return_format: <what to send back>`"


def missing(text: str) -> list[str]:
    return [
        f
        for f in REQUIRED
        if not re.search(rf"^[ \t]*[-*]?[ \t]*{f}[ \t]*:[ \t]*\S", text, re.M | re.I)
    ]


async def check(db: Database, notifier: Any, agent_id: str, text: str) -> str:
    """ "" or the warning to hand back with what was sent. Raises (422) where the gate refuses."""
    lacking = missing(text)
    if not lacking:
        return ""
    verdict = await gates.check(
        db, notifier, "directive_fields", agent_id, f"missing {', '.join(lacking)}"
    )
    if verdict.blocked:
        raise HubError(422, f"{verdict.message}. To send it, {HOW}.")
    return f"{verdict.message}. Next time {HOW}." if verdict.message else ""


def compose(done_when: str, may_touch: str, return_format: str) -> str:
    """The console form's three boxes as lines."""
    given = zip(REQUIRED, (done_when, may_touch, return_format), strict=True)
    return "\n".join(f"{k}: {' '.join(v.split())}" for k, v in given if v.strip())
