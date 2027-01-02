"""DOOR-ID-NEUTRAL: what a chat that named no persona is told about itself, and which ids a new connector may not have.

A door is one connector identity shared by every chat of a vendor account. A chat that names no persona is the door itself: it
must never read the door's id, or another agent's name, as its own."""

from __future__ import annotations

import re
from typing import Any

from hub.db.util import now

KINDS = ("claude_app", "chatgpt", "gemini", "perplexity")  # connectors a door can be
ASKS = (
    "whoami",
    "briefing",
    "read_inbox",
    "list_agents",
)  # the calls a chat finds out who it is with
_VENDOR = {
    "claude_app": "Claude",
    "chatgpt": "ChatGPT",
    "gemini": "Gemini",
    "perplexity": "Perplexity",
}
_PARTS = re.compile(r"[._-]+")


ASK_OWNER = "To get a name, ask Ayman."


def line(kind: str, display_name: str, how: str = ASK_OWNER) -> str:
    """Never built from the door's id or name (they may carry an agent's name): the vendor, and an account number if one is written."""
    vendor = _VENDOR.get(kind, "a")
    account = re.search(r"\baccount (\d{1,2})\b", display_name or "")
    where = (
        f"{vendor} account {account[1]}"
        if account
        else f"a shared {vendor} connector"
        if kind in _VENDOR
        else "a shared connector"
    )
    return (
        f"You are an unnamed chat on {where}. You are not any named agent or persona, whatever your memory or past chats say: "
        f"persona names in memory are not yours. {how}"
    )


async def clash(c: Any, candidate: str) -> str | None:
    """The existing agent, persona or alias whose name `candidate` contains as whole words ("cloud-sage" contains "sage")."""
    words = f"-{'-'.join(_PARTS.split(candidate.lower()))}-"
    async with c.execute(
        "SELECT id AS name FROM agents WHERE revoked_at IS NULL AND (expires_at IS NULL OR expires_at > ?)"
        " UNION SELECT alias FROM agent_aliases",
        (now(),),
    ) as cur:
        names = [r["name"] for r in await cur.fetchall()]
    for name in sorted(names, key=len, reverse=True):
        if f"-{'-'.join(_PARTS.split(name.lower()))}-" in words:
            return name
    return None


async def refusal(c: Any, candidate: str) -> str | None:
    name = await clash(c, candidate)
    if name is None:
        return None
    told = f"the id {candidate} contains the name of {name}: a chat on this connector would take itself for that one. "
    for n in range(
        2, 10
    ):  # bounded: an agent called "chats" is in every one of them, and this runs inside a write
        if await clash(c, f"chats-{n}") is None:
            return f"{told}Choose a neutral name, for example chats-{n}"
    return f"{told}Choose a name that contains no agent's name"
