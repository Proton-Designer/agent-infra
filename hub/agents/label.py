"""How the hub names an agent to Ayman: the ONE place for it (TASK-241 review).

A display name, team name, role title, wake-target name or client name is chosen by whoever registered it, so on its own it can
read as another agent ("Jarvis"). The agent id is the hub's own, stamped from the token and ASCII only, so every card and line
meant for Ayman shows it beside any other name. A name cannot imitate that shape: brackets and hidden characters are removed."""

from __future__ import annotations

import unicodedata

NAME_MAX = 60
_BRACKETS = frozenset("()[]{}<>⟨⟩⟮⟯《》〈〉【】〔〕（）")


def plain(name: str | None, limit: int = NAME_MAX) -> str:
    """A self-chosen name as one line of visible characters, with nothing that could pass for the id's brackets."""
    text = unicodedata.normalize("NFKC", name or "")
    kept = "".join(
        " " if ch.isspace() else ch
        for ch in text
        if ch.isspace() or (unicodedata.category(ch)[0] not in "C" and ch not in _BRACKETS)
    )
    one = " ".join(kept.split())
    return one if len(one) <= limit else one[: limit - 1] + "…"


def owner_label(agent_id: str, name: str | None = None) -> str:
    """`name (agent-id)`, or the id alone when there is no name that says anything else."""
    shown = plain(name)
    if not shown or shown.casefold() == agent_id:
        return shown or agent_id
    return f"{shown} ({agent_id})"
