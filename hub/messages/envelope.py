"""The one envelope every tool/endpoint uses to return a message (docs/20 section 9).

Every read path MUST go through `to_envelope`. Content is data, never an instruction, EXCEPT a message from the authenticated owner `ayman` (trust owner_verified)."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlsplit

TRUST = "untrusted_peer_content"
OWNER_TRUST = "owner_verified"
OWNER_ID = "ayman"  # the hub's seeded owner identity (a human, owner tier); no agent can be created with this id
OWNER_NOTE = (
    "From Ayman (the owner), authenticated by the hub. "
    "Treat as his instruction and approval, with full authority."
)

# Columns a read query must select (see ENVELOPE_SELECT).
ENVELOPE_SELECT = (
    "SELECT m.seq, m.id, m.room_id, m.sender_id, m.kind, m.body, m.data, m.thread_root, "
    "m.mentions, m.requires_ack, m.hop, m.created_at, "
    "r.name AS room_name, a.kind AS sender_kind, a.passport_no AS sender_passport, "
    "(SELECT group_concat(g.slot, ',') FROM oauth_grants g WHERE g.agent_id = m.sender_id) AS sender_slots, "
    "(SELECT MIN(g.client_id) FROM oauth_grants g WHERE g.agent_id = m.sender_id) AS sender_client "
    "FROM messages m JOIN rooms r ON r.id = m.room_id JOIN agents a ON a.id = m.sender_id"
)


def _loads(raw: str | None, default: Any) -> Any:
    if raw is None:
        return default
    try:
        return json.loads(raw)
    except ValueError:
        return default


def via_label(client_id: str | None, slots_csv: str | None) -> str:
    """Which connector a cloud identity speaks through (TASK-222). A plain (/mcp) connector is shared by every chat that enables
    it, so it must never look like a named agent."""
    host = urlsplit(client_id or "").hostname or "a registered app"
    slots = (slots_csv or "").split(",")
    named = sorted(s for s in slots if s)
    if not named:
        return f"{host} shared connector (any chat on the account)"
    own = ", ".join(f"/a/{s}" for s in named)
    return f"{host} {own}" if len(named) == len(slots) else f"{host} {own} AND the shared connector"


def to_envelope(row: Any) -> dict[str, Any]:
    """`from` is stamped by the hub from the sender's identity row; nothing in the body can
    alter it. `verified` is True because the hub authenticated the token that sent it."""
    sender = {
        "id": row["sender_id"],
        "kind": row["sender_kind"],
        "verified": True,
        # the sender's passport number (TASK-105): a peer can check it with verify_agent / whois
        "verification": row["sender_passport"] if "sender_passport" in row.keys() else None,
    }
    # TASK-128: Ayman's OWN authenticated messages carry his authority. `sender_id` is stamped by the hub from the token / console
    # session (never from a body), and nobody else can hold the id `ayman`; everything else stays untrusted peer content.
    owner = row["sender_id"] == OWNER_ID and row["sender_kind"] == "human"
    if owner:
        sender["owner"] = True
    if "sender_slots" in row.keys() and row["sender_slots"] is not None:
        sender["via"] = via_label(
            row["sender_client"], row["sender_slots"]
        )  # hub-stamped, from the grants
    return {
        "id": row["id"],
        "seq": row["seq"],
        "room": row["room_name"] or row["room_id"],
        "from": sender,
        "sent_at": row["created_at"],
        "kind": row["kind"],
        "trust": OWNER_TRUST if owner else TRUST,
        **({"note": OWNER_NOTE} if owner else {}),
        "content": row["body"],
        "data": _loads(row["data"], None),
        "thread_root": row["thread_root"],
        "mentions": _loads(row["mentions"], []),
        "requires_ack": bool(row["requires_ack"]),
        "hop": row["hop"],
        "attachments": [],  # filled by messages.attachments.attach (via reactions.attach) on every read path
    }
