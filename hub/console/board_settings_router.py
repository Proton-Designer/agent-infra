"""The Settings tab of the new Board (`/dashboard/board/settings`): sources, sorting, the parts, privacy and what agents know.
Ayman's own console session only, like the Board page, whose presses, two-step questions and audit it uses
(hub/console/board_router.py). All of it answers 404 while `board_mode` is off."""

from __future__ import annotations

from functools import partial
from typing import Any

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from hub.auth.deps import AuthContext, get_db
from hub.auth.limiter import client_ip
from hub.collectors import config
from hub.console import board_router as board
from hub.console import board_settings_view as view
from hub.console import rules as rules_view
from hub.console import service as console
from hub.console.compress import Compressed
from hub.dashboard import auth
from hub.dashboard.router import _owner_or_redirect, render
from hub.db.audit import audit
from hub.domains.mode import board_mode
from hub.rooms.errors import HubError
from hub.sources import chats as picking
from hub.sources import imessage, service


async def _board_on(request: Request) -> None:
    """The one place this tab asks whether the new Board exists (`board_mode`, over HUB_BOARD)."""
    if await board_mode(get_db(request), request.app.state.settings.board) == "off":
        raise HTTPException(404, detail={"code": "not_found", "message": "not found"})


router = APIRouter(
    prefix="/dashboard",
    tags=["console"],
    include_in_schema=False,
    route_class=Compressed,
    dependencies=[Depends(_board_on)],
)
AT = "/dashboard/board-settings/"
ID, WORD, TEXT = board.ID, board.WORD, board.TEXT


async def _ctx(request: Request) -> AuthContext:
    return await auth.owner(request)


async def _body(request: Request, *, row: str = "", **more: Any) -> HTMLResponse:
    """`row`: the row he pressed in. What came of it is said there, and a question gives the keyboard back to it."""
    for key in ("said", "ask"):
        if more.get(key):
            more[key] = {**more[key], "row": row}
    data = await view.page(board._board(request), await _ctx(request), board._now())  # noqa: SLF001
    six = await board_mode(get_db(request), request.app.state.settings.board) == "on"
    # the tab strip is drawn again too: with the same tabs as on the whole page
    data["bar"] = {"menu_six": six, "trial_tab": six and data["sorting"]["mode"] != "off"}
    return render(request, "console/_board_settings.html", **data, **more)


@router.get("/board/settings", response_class=HTMLResponse)
async def settings_page(request: Request) -> Response:
    got = await _owner_or_redirect(request)
    if isinstance(got, Response):
        return got
    await board._only_him(request, got)  # noqa: SLF001
    db = get_db(request)
    async with db.write() as c:
        await audit(c, got.agent_id, "dashboard.view", "board-settings", {"ip": client_ip(request)})
    bar = await console.status_bar(db, request.app.state, got.agent_id)
    return render(
        request,
        "console/board_settings.html",
        **await view.page(board._board(request), got, board._now()),  # noqa: SLF001
        bar=bar,
        paused=bar["paused"],
        mode_rows=await rules_view.pill_rows(request, db),
        active="board",
    )


# ---- sources
async def _waiting(db: Any, source_id: str, poll: bool = True) -> dict[str, Any]:
    e = service.entry_of(source_id)
    return {
        "id": e.id,
        "name": e.label,
        "command": view.command(e.kind, e.account),
        "drawn": await service.drawn(db, e.id),
        "poll": poll,
    }


@router.post("/board-settings/connect", response_class=HTMLResponse)
async def connect(
    request: Request,
    source_id: str = Form(max_length=ID),
    again: str = Form(default="", max_length=ID),
    ctx: AuthContext = Depends(board._him),  # noqa: SLF001
) -> HTMLResponse:
    """`again`: it is connected and does not work. While a sign-in is stored nothing tells when a better one is there, so the
    steps are shown without waiting for it."""
    waiting: list[dict[str, Any]] = []

    async def do() -> str:
        b = board._board(request)  # noqa: SLF001
        e = service.entry_of(source_id)
        if again and e.kind != "imessage" and await b.accounts.of(e.kind, e.account).signed_in(e.kind):  # pyright: ignore[reportArgumentType]  # fmt: skip
            waiting.append(await _waiting(b.db, source_id, poll=False))
            return "It keeps what it has. Sign in again with the steps below."
        if await service.connect(b.db, ctx, source_id, b.accounts, board._now()):  # noqa: SLF001
            return "Connected. It starts at now: nothing older is read."
        waiting.append(await _waiting(b.db, source_id))
        return "Not signed in yet. The steps are below."

    async def show(req: Request, **more: Any) -> HTMLResponse:
        return await _body(req, row=source_id, waiting=waiting[0] if waiting else None, **more)

    return await board._act(request, ctx, "sources", "source", source_id, do, show=show)  # noqa: SLF001


@router.post("/board-settings/signin")
async def signin(
    request: Request,
    source_id: str = Form(max_length=ID),
    drawn: str = Form(default="", max_length=ID),
    ctx: AuthContext = Depends(board._him),  # noqa: SLF001
) -> Response:
    """The waiting panel asks every few seconds. 204 (nothing changes on screen) until the sign-in is there; then it connects.
    A panel from before another press on that source connects nothing and goes away."""
    b = board._board(request)  # noqa: SLF001
    try:
        done = await service.connect(
            b.db, ctx, source_id, b.accounts, board._now(), panel=drawn  # noqa: SLF001
        )  # fmt: skip
    except service.Stale:
        text = "This source was connected or disconnected meanwhile: here is how it stands now."
        return await _body(
            request, row=source_id, said={"at": "sources", "bad": False, "text": text}
        )
    except HubError:
        done = False
    if not done:
        return Response(status_code=204)
    said = {"at": "sources", "bad": False, "text": "Signed in and connected. It starts at now."}
    return await _body(request, row=source_id, said=said)


@router.post("/board-settings/disconnect", response_class=HTMLResponse)
async def disconnect(
    request: Request,
    source_id: str = Form(max_length=ID),
    ct: str = Form(default="", max_length=WORD),
    ctx: AuthContext = Depends(board._him),  # noqa: SLF001
) -> HTMLResponse:
    """One that a part of the board reads is asked about first: what the part tells him stops with it."""
    b = board._board(request)  # noqa: SLF001
    if stops := await view.stops_with(b, ctx, source_id):
        label = service.entry_of(source_id).label
        ask: dict[str, Any] = {
            "at": "sources", "what": f"Disconnect {label}?", "lines": [stops, "Connect starts it again, from that moment on."],
            "button": "Disconnect", "danger": True, "keep": "Keep it", "action": AT + "disconnect",
            "fields": [("source_id", source_id)],
        }  # fmt: skip
        page = await board._confirmed(
            request, ctx, "board-source-off", source_id, ask, ct, partial(_body, row=source_id)
        )  # noqa: SLF001
        if page is not None:
            return page
    offer: list[str] = []

    async def do() -> str:
        await service.disconnect(get_db(request), ctx, source_id, board._now())  # noqa: SLF001
        offer.append(service.entry_of(source_id).label)
        return "Disconnected. Nothing more is read."

    async def show(req: Request, **more: Any) -> HTMLResponse:
        if offer:  # and now: delete what was stored of it?
            more["ask"] = {**_delete_question(ctx, source_id, offer[0]), "inline": True}
        return await _body(req, row=source_id, **more)

    return await board._act(request, ctx, "sources", "source", source_id, do, show=show)  # noqa: SLF001


def _delete_question(ctx: AuthContext, source_id: str, label: str) -> dict[str, Any]:
    ct = board.confirm.mint("board-source-forget", source_id, ctx.agent_id)
    stays = "The sign-in stays in the Keychain of the Mini until you remove it there."
    if service.entry_of(source_id).kind == "imessage":
        stays = "Your choice of chats goes too: to read them again you choose them again."
    return {
        "at": "sources", "what": f"Also delete what was stored from {label}?",
        "lines": [
            "The list of what waited to be sorted, and what was noted about it, goes. What is on Home stays.",
            stays,
        ],
        "button": "Delete it", "danger": True, "keep": "Keep it",
        "action": AT + "forget", "fields": [("source_id", source_id), ("ct", ct)],
    }  # fmt: skip


@router.post("/board-settings/forget", response_class=HTMLResponse)
async def forget_source(
    request: Request,
    source_id: str = Form(max_length=ID),
    ct: str = Form(default="", max_length=WORD),
    ctx: AuthContext = Depends(board._him),  # noqa: SLF001
) -> HTMLResponse:
    label = service.entry_of(source_id).label
    ask = _delete_question(ctx, source_id, label)
    ask["fields"] = [("source_id", source_id)]  # _confirmed adds a token of its own
    page = await board._confirmed(
        request, ctx, "board-source-forget", source_id, ask, ct, partial(_body, row=source_id)
    )  # noqa: SLF001
    if page is not None:
        return page

    async def do() -> str:
        n = await service.forget(get_db(request), ctx, source_id)
        cfg = board._board(request).collect  # noqa: SLF001
        await imessage.publish(get_db(request), cfg)
        if service.entry_of(source_id).kind == "imessage":
            await picking.empty(cfg)  # fewer chats: no password
        return f"Deleted: {n} stored entr{'y' if n == 1 else 'ies'}."

    return await board._act(
        request, ctx, "sources", "source", source_id, do, show=partial(_body, row=source_id)
    )  # noqa: SLF001


# ---- iMessage: which chats (hub/sources/chats.py). Posts, so that no chat's id or search is in an access log
CHAT_ID = 200


async def _with_picker(
    request: Request,
    query: str,
    pressed: tuple[set[str], set[str]] | None = None,
    **more: Any,
) -> HTMLResponse:
    picker = await view.picker(
        board._board(request), await _ctx(request), board._now(), query, pressed  # noqa: SLF001
    )  # fmt: skip
    return await _body(request, row="imessage", picker=picker, **more)


def _search(q: str) -> str:
    return " ".join(q.split())[:80]


def _boxes(shown: list[str], on: list[str]) -> tuple[set[str], set[str]]:
    """The chats a panel showed, and the ticked ones among them."""
    if len(shown) > 1000 or len(on) > 1000 or any(len(i) > CHAT_ID for i in (*shown, *on)):
        raise HTTPException(400, detail={"code": "bad_request", "message": "too much"})
    return set(shown), set(on)


@router.post("/board-settings/chats", response_class=HTMLResponse)
async def chats(
    request: Request,
    q: str = Form(default="", max_length=TEXT),
    shown: list[str] = Form(default=[]),
    on: list[str] = Form(default=[]),
    ctx: AuthContext = Depends(board._him),  # noqa: SLF001
) -> HTMLResponse:
    """Opens the panel, or searches in it: what is ticked and not saved yet comes along."""
    await board._noted(request, ctx, "chats", "imessage", True)  # noqa: SLF001
    return await _with_picker(request, _search(q), _boxes(shown, on) if shown else None)


# the passwords carry no length rule here: a refusal by the framework could say the value back
@router.post("/board-settings/chats-save", response_class=HTMLResponse)
async def chats_save(
    request: Request,
    password: str = Form(default=""),
    q: str = Form(default="", max_length=TEXT),
    shown: list[str] = Form(default=[]),
    on: list[str] = Form(default=[]),
    ctx: AuthContext = Depends(board._him),  # noqa: SLF001
) -> HTMLResponse:
    b = board._board(request)  # noqa: SLF001
    boxes = _boxes(shown, on)
    done: list[bool] = []

    async def do() -> str:
        said = await picking.save(b.db, ctx, b.collect, *boxes, password, board._now())  # noqa: SLF001
        done.append(True)
        return said

    async def show(req: Request, **more: Any) -> HTMLResponse:
        if done:  # the dialog closes; what came and went is said in the row
            return await _body(req, row="imessage", **more)
        # refused: only the foot of the dialog is drawn again, so ticks, search and scroll stay as he left them
        page = await _with_picker(req, _search(q), boxes, **more)
        part = "#chats-foot" if b'id="chats-foot"' in page.body else "#chats-in"
        page.headers["HX-Retarget"] = page.headers["HX-Reselect"] = part
        return page

    return await board._act(request, ctx, "chats", "chats_save", "imessage", do, show=show)  # noqa: SLF001


@router.post("/board-settings/chats-password", response_class=HTMLResponse)
async def chats_password(
    request: Request,
    old: str = Form(default=""),
    new: str = Form(default=""),
    again: str = Form(default=""),
    ctx: AuthContext = Depends(board._him),  # noqa: SLF001
) -> HTMLResponse:
    b = board._board(request)  # noqa: SLF001

    async def do() -> str:
        return await picking.change_password(ctx, b.collect, old, new, again)

    show = partial(_body, row="imessage")
    return await board._act(
        request, ctx, "chats-password", "chats_password", "imessage", do, show=show
    )  # noqa: SLF001


# ---- sorting
@router.post("/board-settings/sorting", response_class=HTMLResponse)
async def sorting(
    request: Request,
    to: str = Form(max_length=ID),
    ct: str = Form(default="", max_length=WORD),
    ctx: AuthContext = Depends(board._him),  # noqa: SLF001
) -> HTMLResponse:
    if to not in config.MODES:
        raise HTTPException(400, detail={"code": "bad_mode", "message": "no such mode"})
    b = board._board(request)  # noqa: SLF001
    now_is = await view.sorting(b)

    async def do() -> str:
        if to != "off" and not now_is["account"]:
            raise HubError(409, "choose the Claude account for sorting first")
        await board.view.set_state(
            b.db, ctx, config.SORTER_KEY, to, "board.sorter", board._now(), to=to
        )  # noqa: SLF001
        return f"Sorting: {board.view.MODE_WORDS[to]}."

    # its words go to Claude from here on: asked for, unless it was running already in a mode that does more
    if to != "off" and now_is["account"] and to != now_is["mode"] and now_is["mode"] != "on":
        ask = {
            "at": "sorting", "what": "Switch on sorting?" if to == "on" else "Try sorting?",
            "lines": [view.SORTING[to]], "button": "Switch on" if to == "on" else "Start the trial",
            "action": AT + "sorting", "fields": [("to", to)],
        }  # fmt: skip
        page = await board._confirmed(
            request, ctx, "board-sorter", to, ask, ct, partial(_body, row="sort-mode")
        )  # noqa: SLF001
        if page is not None:
            return page
    return await board._act(
        request, ctx, "sorting", "sorter", None, do, show=partial(_body, row="sort-mode"), to=to
    )  # noqa: SLF001


@router.post("/board-settings/account", response_class=HTMLResponse)
async def account(
    request: Request,
    folder: str = Form(default="", max_length=TEXT),
    ctx: AuthContext = Depends(board._him),  # noqa: SLF001
) -> HTMLResponse:
    b = board._board(request)  # noqa: SLF001

    async def do() -> str:
        if folder and folder not in b.collect.sorter_accounts:
            raise HubError(422, "that account is not on the list")
        await board.view.set_state(
            b.db, ctx, config.ACCOUNT_KEY, folder, "board.sorter_account", board._now()
        )  # noqa: SLF001
        return "Saved." if folder else "No account chosen: sorting is off."

    return await board._act(
        request, ctx, "sorting", "sorter_account", None, do, show=partial(_body, row="sort-account")
    )  # noqa: SLF001


# ---- parts, privacy, facts
@router.post("/board-settings/mode", response_class=HTMLResponse)
async def mode(
    request: Request,
    part: str = Form(default="", max_length=ID),
    to: str = Form(default="", max_length=ID),
    ct: str = Form(default="", max_length=WORD),
    ctx: AuthContext = Depends(board._him),  # noqa: SLF001
) -> HTMLResponse:
    return await board.switch(
        request, ctx, part, to, ct, show=partial(_body, row=f"part-{part}"), action=AT + "mode"
    )


@router.post("/board-settings/keep", response_class=HTMLResponse)
async def keep(
    request: Request,
    days: str = Form(default="", max_length=ID),
    ctx: AuthContext = Depends(board._him),  # noqa: SLF001
) -> HTMLResponse:
    async def do() -> str:
        said = days.strip()
        if not (said.isascii() and said.isdigit() and len(said) <= 5 and 1 <= int(said) <= 3650):
            raise HubError(422, "write a number of days from 1 to 3650")
        await board.view.set_state(
            get_db(request), ctx, config.KEEP_KEY, str(int(said)), "board.keep", board._now(), days=int(said)
        )  # fmt: skip  # noqa: SLF001
        return f"Saved: kept for {int(said)} days."

    return await board._act(
        request, ctx, "privacy", "keep", None, do, {"days": days}, show=partial(_body, row="keep")
    )  # noqa: SLF001
