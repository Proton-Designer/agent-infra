"""`board_mode` (docs/board/DESIGN.md, section 2): one switch for all three tabs of the new Board.

off: the new routes answer 404 and nothing is written. shadow: the present Board stays, the new tabs are beside it. on: the new
Board is the page. hub_state `board_mode` overrides the setting `HUB_BOARD` without a restart."""

from __future__ import annotations

from hub.db.conn import Database

MODE_KEY = "board_mode"
MODES = ("off", "shadow", "on")


async def board_mode(db: Database, default: str) -> str:
    row = await db.fetchone("SELECT value FROM hub_state WHERE key=?", (MODE_KEY,))
    mode = row["value"] if row and row["value"] in MODES else default
    return mode if mode in MODES else "off"
