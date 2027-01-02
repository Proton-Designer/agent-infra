"""How the hub names an agent to Ayman: the ONE place for it (TASK-241 review).

A display name, team name, role title, wake-target name or client name is chosen by whoever registered it, so on its own it can
read as another agent ("Jarvis"). The agent id is the hub's own, stamped from the token and ASCII only, so every card and line
meant for Ayman shows it beside any other name. A name cannot imitate that shape: brackets and hidden characters are removed."""

from __future__ import annotations

import unicodedata
from collections.abc import Iterable, Mapping

from hub.invisible import is_invisible

NAME_MAX = 60
_BRACKETS = frozenset("()[]{}<>⟨⟩⟮⟯《》〈〉【】〔〕（）")


def plain(name: str | None, limit: int = NAME_MAX) -> str:
    """A self-chosen name as one line of visible characters, with nothing that could pass for the id's brackets."""
    text = unicodedata.normalize("NFKC", name or "")
    kept = "".join(
        " " if ch.isspace() else ch
        for ch in text
        if ch.isspace()
        or (unicodedata.category(ch)[0] not in "C" and ch not in _BRACKETS and not is_invisible(ch))
    )
    one = " ".join(kept.split())
    return one if len(one) <= limit else one[: limit - 1] + "…"


def owner_label(agent_id: str, name: str | None = None) -> str:
    """`name (agent-id)`, or the id alone when there is no name that says anything else."""
    shown = plain(name)
    if not shown or shown.casefold() == agent_id:
        return shown or agent_id
    return f"{shown} ({agent_id})"


def unlabelled(full: str) -> str:
    """The name in what `personas.labelled` made: what the chat is called, without the connector it speaks through."""
    return full.rpartition(" · persona")[0] or full


def shown_id(agent_id: str, name: str | None) -> str:
    """The id to print beside a name that is laid out separately: "" when the name already is the id."""
    return "" if plain(name).casefold() in ("", agent_id) else agent_id


# ------------------------------------------------------------------------------------------------ look-alikes (TASK-241b)
# What reads the same to a person, folded to one letter. A small list on purpose: Latin lookalikes in Cyrillic and Greek,
# the digits used for letters, and i / l / 1 / | which most fonts draw alike. No dependency.
_SAME = str.maketrans(
    {
        "i": "l", "1": "l", "|": "l", "ı": "l", "0": "o",
        # Cyrillic
        "а": "a", "в": "b", "е": "e", "ё": "e", "к": "k", "м": "m", "н": "h", "о": "o", "р": "p", "с": "c", "т": "t",
        "у": "y", "х": "x", "і": "l", "ї": "l", "ј": "j", "ѕ": "s", "ԁ": "d", "ԛ": "q", "ԝ": "w", "ѵ": "v", "ӏ": "l",
        # Greek
        "α": "a", "β": "b", "ε": "e", "η": "n", "ι": "l", "κ": "k", "ν": "v", "ο": "o", "ρ": "p", "τ": "t", "υ": "u",
        "χ": "x", "ω": "w",
    }
)  # fmt: skip
# names that mean the hub, its owner or its orchestrator, whether or not such an agent is registered today
RESERVED_NAMES = ("ayman", "jarvis", "jarvis-orch", "system", "hub", "owner")


def skeleton(name: str | None) -> str:
    """NFKC, case-folded, hidden characters and accents gone, confusables folded, letters and digits only."""
    text = unicodedata.normalize("NFKD", unicodedata.normalize("NFKC", name or "").casefold())
    folded = "".join(
        ch for ch in text if unicodedata.category(ch)[0] in "LNPS" and not is_invisible(ch)
    ).translate(_SAME)
    kept = "".join(ch for ch in folded if ch.isalnum())
    return kept.replace("rn", "m").replace("vv", "w")


def looks_like(name: str, others: Iterable[str | None]) -> str | None:
    """The first of `others` (names and ids) or reserved names that `name` could be read as."""
    mine = skeleton(name)
    if not mine:
        return None
    return next((o for o in (*RESERVED_NAMES, *others) if o and skeleton(o) == mine), None)


def short_labels(agents: Mapping[str, tuple[str | None, list[str]]]) -> dict[str, str]:
    """For a picker that shows names alone and the id on hover (Rules scope bar, Ayman 2026-11-28): id -> the name without its
    " (team)" suffix. `agents`: id -> (display name, the names of its teams, which the picker shows beside it). Where a bare
    name would mislead it stays `name (id)`: it reads as another agent's id or a reserved name, or two agents of the same
    teams read the same. An agent in no team that reads like a team member stays `name (id)` too."""
    short: dict[str, str] = {}
    for agent_id, (name, teams) in agents.items():
        text = (name or "").strip()
        for team in teams:
            text = text.removesuffix(f"({team})").rstrip()
        short[agent_id] = plain(text) or agent_id
    ids = {skeleton(i): i for i in agents} | {skeleton(r): r for r in RESERVED_NAMES}
    seen: dict[tuple[str, tuple[str, ...]], int] = {}
    keys = {i: (skeleton(short[i]), tuple(sorted(agents[i][1]))) for i in agents}
    for key in keys.values():
        seen[key] = seen.get(key, 0) + 1
    for agent_id, (name, _) in agents.items():
        mine = keys[agent_id]
        if short[agent_id].casefold() == agent_id:
            continue
        in_teams = {key[0] for key in keys.values() if key[1]}
        like_member = not mine[1] and mine[0] in in_teams
        if ids.get(mine[0], agent_id) != agent_id or seen[mine] > 1 or like_member:
            short[agent_id] = owner_label(agent_id, name)
    return short
