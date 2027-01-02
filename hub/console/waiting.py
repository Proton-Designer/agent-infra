"""NEEDS-ONE-SOURCE: what waits for Ayman, for the whole hub. The Home's two lists, the badge and pill, the morning digest, the
widget's `owner_needs` and the phone all read this, so no two of them can say different numbers."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from hub.console import answerable, needs_card, stream_view
from hub.console.home_decisions import pad_items
from hub.db.conn import Database
from hub.domains.mode import board_mode


@dataclass
class Waiting:
    decisions: list[dict[str, Any]] = field(default_factory=list)  # home_next_view rows
    routing: list[dict[str, Any]] = field(default_factory=list)  # "Assign" rows, then pad items
    read: list[dict[str, Any]] = field(default_factory=list)  # chat rows that ask nothing
    to_read: int = 0
    faults: list[str] = field(default_factory=list)
    card: dict[str, Any] = field(default_factory=dict)

    @property
    def rows(self) -> list[dict[str, Any]]:
        return self.decisions + self.routing

    @property
    def count(self) -> int:
        return len(self.decisions) + len(self.routing)


async def waiting(db: Database, state: Any, owner: str, now: datetime | None = None) -> Waiting:
    from hub.console import home_next_view as view
    from hub.console.scratch_router import note_rows

    now = now or datetime.now(UTC)
    card = await needs_card.build(db, state, owner, now)
    if await board_mode(db, state.settings.board) != "on":  # the present Home lists the card alone
        found = await answerable.split(db, owner, card["rows"])
        return Waiting(
            decisions=[r | {"row": r} for r in found.answer],
            to_read=found.to_read, faults=found.faults, card=card,
        )  # fmt: skip
    v = await view.light(db, state, card, now)
    ask, read, to_read = await stream_view.deck(db, owner, v.rows)
    faults = (await answerable.split(db, owner, card["rows"])).faults
    return Waiting(
        decisions=[r for r in ask if r["kind"] != "Assign"],
        routing=[r for r in ask if r["kind"] == "Assign"] + pad_items(await note_rows(state, now)),
        read=read,
        to_read=to_read,
        faults=faults,
        card=card,
    )
