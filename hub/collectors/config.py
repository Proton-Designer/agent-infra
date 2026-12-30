"""Settings of the collectors and the sources. hub_state overrides the modes and `open_matched_mail` without a restart."""

from __future__ import annotations

from dataclasses import dataclass

from hub.db.conn import Database

MODES = ("off", "shadow", "on")
GMAIL_MODE_KEY, CALENDAR_MODE_KEY = "collect_gmail_mode", "collect_calendar_mode"
OPEN_KEY = "open_matched_mail"  # on | off
SORTER_KEY, ACCOUNT_KEY = "sorter_mode", "sorter_account"  # which Claude account sorts
KEEP_KEY, KEEP_DAYS = "board_keep_days", 90


@dataclass(frozen=True)
class Config:
    gmail_mode: str = "off"
    calendar_mode: str = "off"
    open_matched_mail: bool = False  # may the body of a travel mail be read? Ayman's decision
    tz: str = "America/Chicago"
    hub_mail: str = ""  # the address the hub's own mail comes from
    calendars: tuple[str, ...] = ("primary",)
    sorter_mode: str = "off"  # the setting; `sorter_mode()` below says what counts
    sorter_accounts: tuple[str, ...] = ()  # config folders of Claude accounts he may choose from
    drive_own: tuple[str, ...] = ()  # the hub's own Google accounts: their edits are no news
    messages_reader: str = (
        "/Library/agent-infra-messages"  # the reader's folder, root's (hub/sources/imessage.py)
    )
    messages_wish: str = ""  # the file for the ticks, for allow-chats; empty: none is written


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


async def sorter_account(db: Database, cfg: Config) -> str:
    """The Claude account he chose, if the hub still offers it ("" = none)."""
    value = await _state(db, ACCOUNT_KEY)
    return value if value is not None and value in cfg.sorter_accounts else ""


async def sorter_mode(db: Database, cfg: Config) -> str:
    """off | shadow | on. Off as long as no account is chosen: then nothing is queued and no source is read for it."""
    if not await sorter_account(db, cfg):
        return "off"
    return await mode(db, SORTER_KEY, cfg.sorter_mode)


async def keep_days(db: Database) -> int:
    value = await _state(db, KEEP_KEY)
    if value and value.isascii() and value.isdigit() and 1 <= int(value[:5]) <= 3650:
        return int(value)
    return KEEP_DAYS
