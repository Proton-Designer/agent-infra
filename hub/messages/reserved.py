"""What only the hub may say about a message, and how the hub reads it back.

`data` is the SENDER's own JSON. The hub's typed messages (a directive and its reminder, ask, answer, report, decision) and its notice
keys are therefore refused from anyone else at the one send path, and "is this a directive?" is never read from `data`: it is read from
the hub's own delivery table. Every other key (to, asks, gist, task, brain, ...) stays the sender's: it grants no more than an
@mention does and carries no trust."""

from __future__ import annotations

from typing import Any

from hub.rooms.errors import HubError

RESERVED_KINDS = ("ask", "answer", "report", "decision", "event")
RESERVED_KIND_PREFIX = "directive"  # directive, directive_reminder, directive_overdue, ...
RESERVED_KEYS = ("alert", "chain_key")  # the hub's own notices are found by these


def check_data(data: Any) -> None:
    """422 when a sender's data claims to be something only the hub writes. Compared the way SQL's LIKE would: case does not count."""
    if not isinstance(data, dict):
        return
    for key in RESERVED_KEYS:
        if key in data:
            raise HubError(422, f"data.{key} is set by the hub only")
    kind = data.get("kind")
    if kind is None:
        return
    word = str(kind).strip().lower()
    if word in RESERVED_KINDS or word.startswith(RESERVED_KIND_PREFIX):
        raise HubError(
            422,
            "data.kind: directive, ask, answer, report, decision and event messages are written by the hub only "
            "(use the directive tools: ask, report); pick another kind",
        )


def directive_sql(reader: str = ":me") -> str:
    """SQL over `messages m`: true when the HUB delivered this message to `reader` as a directive. `reader` is a fixed fragment of the
    caller's own query (:me, mem.agent_id), never user input."""
    return f"EXISTS (SELECT 1 FROM goal_deliveries gd WHERE gd.message_id=m.id AND gd.agent_id={reader})"
