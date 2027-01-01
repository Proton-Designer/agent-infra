"""SIGNIN-FROM-HUB: the presses of the "Claude accounts" block. Ayman's own console session only, as the Board's pages are:
no agent can start, see or answer a sign-in. Every answer is the account's row again, with what came of it said there.

The link and the code are never logged or audited, and the code is never sent back to the page."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse

from hub.auth.deps import AuthContext, get_db
from hub.console import board_router as board
from hub.console import claude_view as view
from hub.console import service
from hub.console.compress import Compressed
from hub.dashboard import auth
from hub.dashboard.router import render
from hub.db.audit import audit

router = APIRouter(
    prefix="/dashboard/accounts/{host}/{label}",
    tags=["console"],
    include_in_schema=False,
    route_class=Compressed,
)
GONE = "That sign-in is gone (it ended, or the hub restarted). Start again."


async def _reader(request: Request, ctx: AuthContext = Depends(auth.owner)) -> AuthContext:
    await board._only_him(request, ctx)  # noqa: SLF001
    return ctx


async def _row(request: Request, host: str, label: str) -> dict[str, Any]:
    for r in await view.accounts(get_db(request)):
        if r["host"] == host and r["label"] == label:
            return r
    raise HTTPException(404, detail={"code": "not_found", "message": "no such account"})


def _show(
    request: Request, row: dict[str, Any], said: str = "", needs: int | None = None
) -> HTMLResponse:
    page = render(
        request,
        "console/_claude_account.html",
        r=view.with_attempt(request, row),
        said=said,
        needs=needs,
    )
    page.headers["Cache-Control"] = "no-store"  # it can hold the link
    return page


async def _noted(request: Request, ctx: AuthContext, what: str, row: dict[str, Any]) -> None:
    async with get_db(request).write() as c:
        await audit(c, ctx.agent_id, what, f"{row['host']}/{row['label']}", {})


@router.get("/signin", response_class=HTMLResponse)
async def state(
    request: Request, host: str, label: str, a: str = "", ctx: AuthContext = Depends(_reader)
) -> HTMLResponse:
    row = await _row(request, host, label)
    attempt = request.app.state.signins.get(host, label)
    gone = a and attempt is None
    needs = None
    if (
        attempt and attempt.state == "done"
    ):  # what needed him no longer does: the counts go with the row
        needs = (await service.status_bar(get_db(request), request.app.state, ctx.agent_id))[
            "needs"
        ]
    return _show(request, row, GONE if gone else "", needs)


@router.post("/signin", response_class=HTMLResponse)
async def start(
    request: Request,
    host: str,
    label: str,
    ctx: AuthContext = Depends(board._him),  # noqa: SLF001
) -> HTMLResponse:
    row = await _row(request, host, label)
    if not row["here"]:
        return _show(
            request, row, f"{row['machine']} is not reporting, so the sign-in cannot start."
        )
    request.app.state.signins.start(host, label)
    await _noted(request, ctx, "claude.signin.start", row)
    return _show(request, row)


@router.post("/code", response_class=HTMLResponse)
async def code(
    request: Request,
    host: str,
    label: str,
    a: str = Form(default=""),
    code: str = Form(default=""),
    ctx: AuthContext = Depends(board._him),  # noqa: SLF001
) -> HTMLResponse:
    row = await _row(request, host, label)
    if request.app.state.signins.send_code(host, label, a, code.strip()):
        await _noted(request, ctx, "claude.signin.code", row)
        return _show(request, row)
    now = request.app.state.signins.get(host, label)
    if now is not None and now.id == a and now.state == "link":
        return _show(request, row, "That does not look like the code. Copy all of it, then paste.")
    return _show(request, row, "" if now is not None and now.id == a else GONE)


@router.post("/cancel", response_class=HTMLResponse)
async def cancel(
    request: Request,
    host: str,
    label: str,
    a: str = Form(default=""),
    ctx: AuthContext = Depends(board._him),  # noqa: SLF001
) -> HTMLResponse:
    row = await _row(request, host, label)
    request.app.state.signins.cancel(host, label, a)
    await _noted(request, ctx, "claude.signin.cancel", row)
    return _show(request, row, "Cancelled. The old sign-in is as it was.")
