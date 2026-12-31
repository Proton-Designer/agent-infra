"""What the Settings tab of the Board shows (hub/console/board_settings_router.py). Reads only. The parts and the privacy switches
are the same as on the present Board page (hub/console/board_view.py)."""

from __future__ import annotations

from datetime import datetime
from pathlib import PurePosixPath
from typing import Any

from hub.auth.deps import AuthContext
from hub.board import Board
from hub.collectors import config
from hub.console import board_owners_view, board_view
from hub.sources import chats, chats_helper, imessage, service

GROUPS = ("Email", "Calendar and files", "Messages", "Later")
SORTING = {
    "on": "Haiku reads what is new in your connected sources and makes projects from it.",
    "shadow": "Haiku reads what is new in your connected sources and writes down what it would do. It makes no project and asks nobody.",
}


def command(kind: str, account: str) -> str:
    """What he runs on the Mini to sign in."""
    return f"uv run python scripts/board_connect_google.py {kind} {account}"


async def picker(
    board: Board,
    ctx: AuthContext,
    now: datetime,
    query: str = "",
    pressed: tuple[set[str], set[str]] | None = None,
) -> dict[str, Any]:
    """The "Choose chats" panel. It asks the Messages reader: only after his press."""
    got = await chats.picker(board.db, ctx, board.collect, now, query, pressed)
    for rows in (
        got.groups,
        got.ones,
    ):  # his own on top: the list scrolls, and they must not be lost further down
        rows.sort(key=lambda r: not r.chosen)
    return {
        "p": got,
        "install": "" if got.helper else chats_helper.install_command(),
        "query": query,
        "was": {  # ticked and saved: the page counts what differs from it
            r["chat_id"]
            for r in await board.db.fetchall(
                "SELECT chat_id FROM source_chats WHERE source_id=?", (chats.SOURCE,)
            )
        },
    }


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


Words = tuple[
    str, str, str
]  # how it stands in a word or two, what that means, and its colour: ok | bad | ""
UNTIL_SORTING = "Nothing is read until sorting is on."


def _chat_words(s: service.Seen, chosen: int, code: str, sorting_on: bool) -> Words:
    how_many = f"{chosen} chat{'' if chosen == 1 else 's'} chosen."
    if s.state != "on":
        return "Not connected.", how_many if chosen else "", ""
    wrong = {
        "no_access": "The Messages reader may not read Messages.",
        "no_reader": "The Messages reader on the Mac Mini is not running.",
        "no_database": "There is no Messages database on this machine.",
        "no_allow": "The Messages reader has no list of chats that counts.",
    }
    if code in wrong:
        return "Not working.", f"{wrong[code]} Choose chats shows what to do.", "bad"
    if s.alarm:
        return "Not working.", "Nothing could be read for 10 minutes.", "bad"
    if code == "waits":
        return "Not saved.", f"{how_many} The reader's list differs from your choice.", "bad"
    if code == "old_reader":
        return "Old reader.", "The Messages reader on the Mac Mini is older than the hub expects.", "bad"  # fmt: skip
    return "Connected.", how_many if sorting_on else f"{how_many} {UNTIL_SORTING}", "ok"


STOPS = {
    "gmail": "The mail and flight news on Home stop too, and their alerts.",
    "calendar": "The calls and flights on Home stop too, and the reminders before them.",
}


async def stops_with(board: Board, ctx: AuthContext, source_id: str) -> str:
    """What else ends when this source is disconnected; "" when no part of the board reads it."""
    for s in await service.sources(board.db, ctx, board.accounts, board.collect):
        if s.entry.id == source_id and s.part and s.state != "off":
            return STOPS[s.entry.kind]
    return ""


def _state_words(s: service.Seen, sorting_on: bool, mail_part: bool) -> Words:
    if s.state == "on":
        if not s.signed_in:
            return "Signed out.", "The stored sign-in is gone.", "bad"
        if s.alarm:
            return "Not working.", "Nothing could be read for 10 minutes. It may need a new sign-in.", "bad"  # fmt: skip
        if not s.last_ok and not sorting_on and not mail_part:
            return "Connected.", UNTIL_SORTING, "ok"
        return "Connected.", "", "ok"
    if s.read_by_part:
        return "Read for the board.", "Connect it to have it sorted too.", "ok"
    if s.state == "off":
        return "Disconnected.", "Nothing is read.", ""
    return "Not connected.", "", ""


async def page(board: Board, ctx: AuthContext, now: datetime) -> dict[str, Any]:
    seen = await service.sources(board.db, ctx, board.accounts, board.collect)
    status = await board_view._status(board, now)  # noqa: SLF001  the same parts as on the Board page
    sort = await sorting(board)
    modes = {p["id"]: p["mode"] for p in status["parts"]}
    row = await board.db.fetchone(
        "SELECT COUNT(*) AS n FROM source_chats WHERE source_id=?", (chats.SOURCE,)
    )
    chosen = row["n"] if row else 0
    code = await imessage.last_code(board.db)
    groups: dict[str, list[dict[str, Any]]] = {g: [] for g in GROUPS}
    for s in seen:
        e = s.entry
        head, words, tone = "", "", ""
        if e.kind == "imessage":
            head, words, tone = _chat_words(s, chosen, code, sort["mode"] != "off")
        elif e.kind and not e.needs:
            part = modes.get({"gmail": "gmail", "calendar": "calendar"}.get(e.kind, ""), "off")
            head, words, tone = _state_words(s, sort["mode"] != "off", part != "off")
        groups[e.group].append(
            {
                "id": e.id,
                "name": e.label,
                "does": e.does,
                "later": not e.kind,
                "needs": e.needs,
                "pick": e.kind == "imessage",
                "can_connect": e.kind != "imessage" or chosen > 0,
                "state": s.state,
                "head": head,
                "words": words,
                "tone": tone,
                "again": s.state == "on" and tone == "bad" and e.kind != "imessage",
                "last_ok": s.last_ok if s.state == "on" else None,
                "waiting": s.waiting,
                "reads": s.state == "on" or s.read_by_part,
                "stored": s.state == "off" and (s.stored > 0 or bool(service.FORGET)),
            }
        )
    settings = await board_view._settings(board)  # noqa: SLF001
    rows = [r for g in groups.values() for r in g]
    bad = [{"at": f"src-{r['id']}", "name": r["name"]} for r in rows if r["tone"] == "bad"]
    if sort["wanted"] != "off" and not sort["account"]:
        bad.append({"at": "sort-account", "name": "Sorting"})
    return {
        "glance": {"on": sum(r["state"] == "on" and r["tone"] == "ok" for r in rows), "bad": bad},
        **await board_owners_view.tabs(board, now, "settings"),
        "groups": [{"name": name, "rows": rows} for name, rows in groups.items() if rows],
        "sorting": sort,
        "parts": status["parts"],
        "all_off": status["all_off"],
        "switches": settings["switches"],
        "keep_days": await config.keep_days(board.db),
        "words": board_view.MODE_WORDS,
        "facts_on": status["facts_on"],
    }
