"""What the Settings tab of the Board shows (hub/console/board_settings_router.py). Reads only. The parts, the privacy switches
and the known facts are the same as on the present Board page (hub/console/board_view.py)."""

from __future__ import annotations

from datetime import datetime
from pathlib import PurePosixPath
from typing import Any

from hub.auth.deps import AuthContext
from hub.board import Board
from hub.collectors import config
from hub.console import board_owners_view, board_view
from hub.sources import service

GROUPS = ("Email", "Calendar and files", "Messages", "Later")
SORTING = {
    "on": "Haiku reads what is new in your connected sources and makes projects from it.",
    "shadow": "Haiku reads what is new in your connected sources and writes down what it would do. It makes no project and asks nobody.",
}


def command(kind: str, account: str) -> str:
    """What he runs on the Mini to sign in."""
    return f"uv run python scripts/board_connect_google.py {kind} {account}"


def accounts(board: Board) -> list[dict[str, str]]:
    folders = list(board.collect.sorter_accounts)
    names = [PurePosixPath(f).name for f in folders]
    return [
        {"value": f, "name": n if n and names.count(n) == 1 else f}
        for f, n in zip(folders, names, strict=True)
    ]


async def sorting(board: Board) -> dict[str, Any]:
    cfg = board.collect
    wanted = await config.mode(board.db, config.SORTER_KEY, cfg.sorter_mode)
    account = await config.sorter_account(board.db, cfg)
    return {
        "mode": await config.sorter_mode(board.db, cfg),
        "wanted": wanted,
        "account": account,
        "accounts": accounts(board),
    }


STOPS = {
    "gmail": "The mail and flight news on your Board stop too, and their alerts.",
    "calendar": "The calls and flights on your Board stop too, and the reminders before them.",
}


async def stops_with(board: Board, ctx: AuthContext, source_id: str) -> str:
    """What else ends when this source is disconnected; "" when no part of the board reads it."""
    for s in await service.sources(board.db, ctx, board.accounts, board.collect):
        if s.entry.id == source_id and s.part and s.state != "off":
            return STOPS[s.entry.kind]
    return ""


def _state_words(s: service.Seen, sorting_on: bool, mail_part: bool) -> tuple[str, bool]:
    """One sentence on how it stands, and whether something is wrong."""
    if s.state == "on":
        if not s.signed_in:
            return "Needs a new sign-in: the stored one is gone.", True
        if s.alarm:
            return "Has not worked for 10 minutes. It may need a new sign-in.", True
        if not s.last_ok and not sorting_on and not mail_part:
            return "Read once sorting is on.", False
        return "Connected", False
    if s.read_by_part:
        return "Read for the board already. Connect it to have it sorted too.", False
    if s.state == "off":
        return "Disconnected: nothing is read.", False
    return "Not connected.", False


async def page(board: Board, ctx: AuthContext, now: datetime, query: str = "") -> dict[str, Any]:
    seen = await service.sources(board.db, ctx, board.accounts, board.collect)
    status = await board_view._status(board, now)  # noqa: SLF001  the same parts as on the Board page
    sort = await sorting(board)
    modes = {p["id"]: p["mode"] for p in status["parts"]}
    groups: dict[str, list[dict[str, Any]]] = {g: [] for g in GROUPS}
    for s in seen:
        e = s.entry
        words, bad = "", False
        if e.kind and not e.needs:
            part = modes.get({"gmail": "gmail", "calendar": "calendar"}.get(e.kind, ""), "off")
            words, bad = _state_words(s, sort["mode"] != "off", part != "off")
        groups[e.group].append(
            {
                "id": e.id,
                "name": e.label,
                "does": e.does,
                "later": not e.kind,
                "needs": e.needs,
                "state": s.state,
                "words": words,
                "bad": bad,
                "last_ok": s.last_ok if s.state == "on" else None,
                "waiting": s.waiting,
                "reads": s.state == "on" or s.read_by_part,
                "stored": s.state == "off" and (s.stored > 0 or bool(service.FORGET)),
            }
        )
    settings = await board_view._settings(board)  # noqa: SLF001
    return {
        **await board_owners_view.tabs(board, now, "settings"),
        "groups": [{"name": name, "rows": rows} for name, rows in groups.items() if rows],
        "sorting": sort,
        "parts": status["parts"],
        "all_off": status["all_off"],
        "switches": settings["switches"],
        "keep_days": await config.keep_days(board.db),
        "words": board_view.MODE_WORDS,
        "facts_on": status["facts_on"],
        "known": await board_view._known(board, now),  # noqa: SLF001
        "card": await board.db.fetchone("SELECT text, built_at FROM fact_cards"),
        "query": query,
        "found": await board_view._found(board.db, query, now) if query else [],  # noqa: SLF001
    }
