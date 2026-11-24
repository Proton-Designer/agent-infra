"""The Home command bar (TASK-171): one box, two destinations. A message that starts with `@agent` goes to that agent as a DM from the
owner (the normal send path wakes it); anything else goes to Jarvis's orchestrator. Pure parsing here; the route does the sending."""

from __future__ import annotations

import re

DEFAULT_TARGET = "jarvis-orch"
_LEAD = re.compile(r"^\s*@([A-Za-z0-9][A-Za-z0-9_.-]{0,79})[\s,:;]*(.*)$", re.S)


class CommandError(ValueError):
    """A readable problem with the command text (shown under the bar)."""


def parse_command(body: str) -> tuple[str, str]:
    """(target, text). No leading @ -> (jarvis-orch, the text). `@agent hello` -> (agent, hello). A bare `@agent` is refused."""
    text = (body or "").strip()
    if not text:
        raise CommandError("Type a message first.")
    m = _LEAD.match(text)
    if not m:
        return DEFAULT_TARGET, text
    target, rest = m.group(1).rstrip(".-_"), m.group(2).strip()
    if not rest:
        raise CommandError(f"Add a message after @{target}.")
    return target, rest
