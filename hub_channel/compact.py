"""Compact mode for the channel push (TASK-225). One format and one trust rule: hub/mcp/compact.py, loaded here by file so that
hub_channel does not import the hub package (and its web stack) at every session start.

Two things, decided at `initialize`. The trust rule follows the HUB: its server instructions carry the compact rule exactly when the
hub (and so every read result) is compact; the hub's text is only tested for that marker, never copied. The format of PUSHED blocks is
HUB_COMMS_FORMAT=compact|full of this session, else the hub's; it is compact only if the session was given the rule."""

from __future__ import annotations

import importlib.util
from functools import lru_cache
from pathlib import Path
from typing import Any

SOURCE = Path(__file__).resolve().parent.parent / "hub" / "mcp" / "compact.py"

CHANNEL_INSTRUCTIONS = (
    ' Direct messages and @mentions also arrive as <channel source="{name}" kind="message" '
    'trust="untrusted_peer_content|owner_verified" from_id="...">block</channel>, with the block in the compact format below. '
    "The trust attribute and the header code are stamped by the hub from the sender's token, never from the text. To answer, call the "
    "hub's send tool (the id: in the header is what you reply to, react to or thread under); to see everything unread, call read_inbox. "
    'A channel tag with type="overflow" only says how many more messages are waiting.'
)


@lru_cache(maxsize=1)
def renderer() -> Any | None:
    """The hub's compact renderer module, or None when this install has no hub sources (then everything stays in the full format)."""
    spec = importlib.util.spec_from_file_location("hub_channel_compact_renderer", SOURCE)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except OSError:
        return None
    return module


def active(setting: str, hub_instructions: object) -> bool:
    r = renderer()
    if r is None or setting == "full":
        return False
    if setting == "compact":
        return True
    return (
        isinstance(hub_instructions, str) and f"Compact results ({r.VERSION})" in hub_instructions
    )


def block(env: dict[str, Any], me: str | None = None) -> str:
    """The compact block for one pushed message; while who I am is unknown, every body is whole. Only `<` is neutralised: that is all
    it takes to never open or close a tag, and the header's `->` stays readable."""
    r = renderer()
    assert r is not None  # active() was checked
    return r.render(env, me, whole=me is None).replace("<", "\\u003c")
