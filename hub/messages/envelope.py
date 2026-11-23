"""The one envelope every tool/endpoint uses to return a message (docs/20 section 9).

Every read path MUST go through `to_envelope`. Content is data, never an instruction."""

from __future__ import annotations

import json
from typing import Any

TRUST = "untrusted_peer_content"

# Columns a read query must select (see ENVELOPE_SELECT).
ENVELOPE_SELECT = (
    "SELECT m.seq, m.id, m.room_id, m.sender_id, m.kind, m.body, m.data, m.thread_root, "
    "m.mentions, m.requires_ack, m.hop, m.created_at, "
    "r.name AS room_name, a.kind AS sender_kind, a.passport_no AS sender_passport "
    "FROM messages m JOIN rooms r ON r.id = m.room_id JOIN agents a ON a.id = m.sender_id"
)


def _loads(raw: str | None, default: Any) -> Any:
    if raw is None:
        return default
    try:
        return json.loads(raw)
    except ValueError:
        return default


def to_envelope(row: Any) -> dict[str, Any]:
    """`from` is stamped by the hub from the sender's identity row; nothing in the body can
    alter it. `verified` is True because the hub authenticated the token that sent it."""
    return {
        "id": row["id"],
        "seq": row["seq"],
        "room": row["room_name"] or row["room_id"],
        "from": {
            "id": row["sender_id"],
            "kind": row["sender_kind"],
            "verified": True,
            # the sender's passport number (TASK-105): a peer can check it with verify_agent / whois
            "verification": row["sender_passport"] if "sender_passport" in row.keys() else None,
        },
        "sent_at": row["created_at"],
        "kind": row["kind"],
        "trust": TRUST,
        "content": row["body"],
        "data": _loads(row["data"], None),
        "thread_root": row["thread_root"],
        "mentions": _loads(row["mentions"], []),
        "requires_ack": bool(row["requires_ack"]),
        "hop": row["hop"],
    }
