"""The Trial tab of the Board (`/dashboard/board/trial`): what the sorter did or would do, his mark on each, how often it was
right per domain, and the switch per domain that gives its tasks to their owner by themselves. Ayman's own console session
only, with the checks of the Owners tab (hub/console/board_owners_router.py). 404 while `board_mode` is off.

A press answers 200 with the tab's body again, what came of it standing where he pressed. Audited with ids only."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, Response

from hub.auth.deps import AuthContext, get_db
from hub.auth.limiter import client_ip
from hub.board import Board
from hub.console import board_owners_router as owners
from hub.console import board_trial_view as view
from hub.console import confirm, service
from hub.console import rules as rules_view
from hub.console.compress import Compressed
from hub.console.text import clean
from hub.dashboard import auth
from hub.dashboard.router import _owner_or_redirect, render
from hub.db.audit import audit
from hub.domains import service as domains
from hub.rooms.errors import HubError
from hub.sorter import trial

ID, WORD, CURSOR = 64, 200, 100

router = APIRouter(
    prefix="/dashboard",
    tags=["console"],
    include_in_schema=False,
    route_class=Compressed,
    dependencies=[Depends(owners._on)],  # noqa: SLF001  the one `board_mode` check of the tabs
)


def _board(request: Request) -> Board:
    return request.app.state.board


def _now() -> datetime:
    return datetime.now(UTC)


def _asked(
    show: str = Query(default="", max_length=ID),
    domain: str = Query(default="", max_length=ID),
    days: str = Query(default="", max_length=ID),
    before: str = Query(default="", max_length=CURSOR),
) -> view.State:
    return view.State.of(show, domain, days, before)


def _sent(
    show: str = Form(default="", max_length=ID),
    domain: str = Form(default="", max_length=ID),
    days: str = Form(default="", max_length=ID),
    before: str = Form(default="", max_length=CURSOR),
) -> view.State:
    return view.State.of(show, domain, days, before)


async def _body(
    request: Request, state: view.State, *, keep: str = "", **more: Any
) -> HTMLResponse:
    data = await view.page(_board(request), _now(), state, keep)
    return render(request, "console/_board_trial.html", **data, **more)


@router.get("/board/trial", response_class=HTMLResponse)
async def trial_page(request: Request, state: view.State = Depends(_asked)) -> Response:
    got = await _owner_or_redirect(request)
    if isinstance(got, Response):
        return got
    await owners._only_him(request, got)  # noqa: SLF001
    db = get_db(request)
    await domains.ensure_seeded(db, request.app.state.settings.board, _now())
    async with db.write() as c:
        await audit(c, got.agent_id, "dashboard.view", "board.trial", {"ip": client_ip(request)})
    bar = await service.status_bar(db, request.app.state, got.agent_id)
    return render(
        request,
        "console/board_trial.html",
        **await view.page(_board(request), _now(), state),
        bar=bar,
        paused=bar["paused"],
        mode_rows=await rules_view.pill_rows(request, db),
        active="board",
    )


@router.get("/board/trial/body", response_class=HTMLResponse)
async def trial_body(
    request: Request,
    state: view.State = Depends(_asked),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    """A filter, or an older page: the body alone."""
    await owners._only_him(request, ctx)  # noqa: SLF001
    return await _body(request, state, focus="h-results" if state.before else "")


@router.post("/board-trial/mark", response_class=HTMLResponse)
async def mark(
    request: Request,
    result: str = Form(max_length=ID),
    to: Literal["right", "wrong", "clear"] = Form(),
    belongs: str = Form(default="", max_length=ID),
    state: view.State = Depends(_sent),
    ctx: AuthContext = Depends(owners._him),  # noqa: SLF001
) -> HTMLResponse:
    right = {"right": True, "wrong": False, "clear": None}[to]
    try:
        await trial.mark(
            get_db(request), ctx, result, right, _now(), domain_id=belongs or None
        )  # fmt: skip
    except HubError as e:
        why: Any = e.detail
        text = str(why["message"] if isinstance(why, dict) else why)
        said = {"at": "results", "bad": True, "text": f"Nothing changed: {text}."}
        return await _body(request, state, keep=result, said=said, focus="h-results")
    focus = f"mk-{result}-right" if right is None else f"ch-{result}"
    return await _body(request, state, keep=result, focus=focus)


@router.post("/board-trial/auto", response_class=HTMLResponse)
async def auto(
    request: Request,
    which: str = Form(max_length=ID),
    to: Literal["on", "off"] = Form(),
    ct: str = Form(default="", max_length=WORD),
    state: view.State = Depends(_sent),
    ctx: AuthContext = Depends(owners._him),  # noqa: SLF001
) -> HTMLResponse:
    db = get_db(request)

    async def said(text: str, bad: bool = False, **more: Any) -> HTMLResponse:
        note = {"at": "accuracy", "bad": bad, "text": text}
        return await _body(request, state, said=note, **more)

    async with db.write() as c:
        this = next((d for d in await domains.tree(c) if d.id == which), None)
    if this is None:
        return await said("Nothing changed: it is no longer there.", True, focus="h-accuracy")
    name = clean(this.path, 130)
    if to == "on" and not this.auto:
        numbers = await trial.accuracy(db, _now(), None)  # all that is kept, whatever he looks at
        count = next(r for r in numbers.rows if r.key == which)
        if why := view.doubt(count):
            # bound to the numbers he was told: other numbers ask again
            subject = f"{which}:{count.marked}:{count.right}"
            got = confirm.verdict(ct, "board-auto", subject, ctx.agent_id) if ct else "none"
            if got != "ok":
                if ct:
                    await confirm.denied(db, request, ctx.agent_id, "board-auto", "board", got)
                if got == "used":
                    return await said("That was already done.", True, focus="h-accuracy")
                ask = {
                    "what": f"{why} Switch on anyway?",
                    "line": f"Sorted tasks of {name} would then go to its owner by themselves.",
                    "fields": state.vals(which=which, to="on", ct=confirm.mint("board-auto", subject, ctx.agent_id)),
                }  # fmt: skip
                return await _body(request, state, ask=ask, focus="ask-no")
    try:
        await domains.set_auto(db, ctx, which, to == "on", _now())
    except HubError:
        return await said("Nothing changed: it is no longer there.", True, focus="h-accuracy")
    if to == "on":
        return await said(f"{name}: sorted tasks now go to its owner by themselves.")
    return await said(f"{name}: sorted tasks wait for you.")
