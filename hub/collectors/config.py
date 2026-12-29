"""Settings of the collectors. hub_state overrides the first three without a restart."""

from __future__ import annotations

from dataclasses import dataclass

from hub.db.conn import Database

MODES = ("off", "shadow", "on")
GMAIL_MODE_KEY, CALENDAR_MODE_KEY = "collect_gmail_mode", "collect_calendar_mode"
OPEN_KEY = "open_matched_mail"  # on | off


@dataclass(frozen=True)
class Config:
    gmail_mode: str = "off"
    calendar_mode: str = "off"
    open_matched_mail: bool = False  # may the body of a travel mail be read? Ayman's decision
    tz: str = "America/Chicago"
    hub_mail: str = ""  # the address the hub's own mail comes from
    calendars: tuple[str, ...] = ("primary",)


async def _state(db: Database, key: str) -> str | None:
    row = await db.fetchone("SELECT value FROM hub_state WHERE key=?", (key,))
    return row["value"] if row else None


async def mode(db: Database, key: str, default: str) -> str:
    value = await _state(db, key)
    if value in MODES:
        return value
    return default if default in MODES else "off"


async def open_mail(db: Database, cfg: Config) -> bool:
    value = await _state(db, OPEN_KEY)
    return value == "on" if value in ("on", "off") else cfg.open_matched_mail
