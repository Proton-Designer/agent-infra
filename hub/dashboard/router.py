"""Owner-only dashboard: Jinja pages, HTMX fragments, an SSE live feed, and the pause button.

Read-only except pause/resume. Message content is untrusted peer data: Jinja autoescapes it and
the feed script writes it with textContent. Never mount this on the public endpoint.
"""

from __future__ import annotations

import asyncio
import json
from collections import defaultdict
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sse_starlette.sse import EventSourceResponse

from hub.agents import service as agents
from hub.auth.audit import audit
from hub.auth.deps import AuthContext, authenticate_token, get_db
from hub.auth.limiter import client_ip
from hub.dashboard import auth
from hub.db.conn import Database
from hub.db.util import now
from hub.delivery.stream import RECHECK_S, _still_valid
from hub.limits import Limits
from hub.messages.envelope import ENVELOPE_SELECT

HERE = Path(__file__).parent
templates = Jinja2Templates(directory=str(HERE / "templates"))  # autoescape on for .html
router = APIRouter(prefix="/dashboard", tags=["dashboard"], include_in_schema=False)

RECENT = 30
SNIPPET = 400
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
}


def render(request: Request, name: str, **ctx: Any) -> HTMLResponse:
    resp = templates.TemplateResponse(request, name, ctx)
    resp.headers.update(SECURITY_HEADERS)
    return resp


async def _paused(request: Request) -> bool:
    return await Limits.is_paused(request.app.state.db)


def _short(env_row: Any) -> dict[str, Any]:
    body = env_row["body"]
    return {
        "seq": env_row["seq"],
        "id": env_row["id"],
        "room": env_row["room_name"] or env_row["room_id"],
        "from": env_row["sender_id"],
        "kind": env_row["kind"],
        "sent_at": env_row["created_at"],
        "content": body if len(body) <= SNIPPET else body[:SNIPPET] + "…",
    }


async def agents_by_machine(db: Database) -> list[tuple[str, list[dict[str, Any]]]]:
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for a in await agents.list_agents(db):
        groups[a["machine"] or "(no machine)"].append(a)
    return sorted(groups.items())


async def rooms_summary(db: Database) -> list[dict[str, Any]]:
    rows = await db.fetchall(
        "SELECT r.id, r.name, r.kind, r.topic,"
        " (SELECT COUNT(*) FROM members m WHERE m.room_id = r.id) AS members,"
        " (SELECT MAX(created_at) FROM messages x WHERE x.room_id = r.id) AS last_activity,"
        " (SELECT COUNT(*) FROM messages x WHERE x.room_id = r.id AND x.created_at > ?) AS last_hour"
        " FROM rooms r WHERE r.archived_at IS NULL ORDER BY last_activity DESC, r.name",
        (_hour_ago(),),
    )
    return [dict(r) for r in rows]


def _hour_ago() -> str:
    from hub.auth.tokens import in_seconds

    return in_seconds(-3600)


async def recent_messages(db: Database) -> list[dict[str, Any]]:
    rows = await db.fetchall(
        ENVELOPE_SELECT + " ORDER BY m.seq DESC LIMIT ?", (RECENT,)
    )  # all rooms: the owner sees everything, and page views are audited
    return [_short(r) for r in rows]


async def _owner_or_redirect(request: Request) -> AuthContext | Response:
    try:
        return await auth.owner(request)
    except HTTPException as e:
        if e.status_code == 401:
            return RedirectResponse("/dashboard/login", status_code=303)
        raise


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request) -> HTMLResponse:
    return render(request, "login.html", error=None)


@router.post("/login")
async def login(request: Request, token: str = Form(max_length=200)) -> Response:
    auth.check_csrf(request, htmx=False)
    db = get_db(request)
    try:
        ctx = await authenticate_token(request, db, token.strip())
        await auth.require_owner(request, ctx, token.strip())
    except HTTPException as e:
        resp = render(request, "login.html", error="Not accepted: owner token required.")
        resp.status_code = e.status_code if e.status_code in (403, 429) else 401
        return resp
    async with db.write() as c:
        await audit(c, ctx.agent_id, "dashboard.login", None, {"ip": client_ip(request)})
    resp = RedirectResponse("/dashboard", status_code=303)
    secure = request.headers.get("x-forwarded-proto") == "https" and auth._peer_is_loopback(request)
    resp.set_cookie(
        auth.COOKIE, token.strip(), max_age=auth.COOKIE_TTL_S, httponly=True,
        samesite="strict", secure=secure, path="/dashboard",
    )  # fmt: skip
    return resp


@router.post("/logout")
async def logout(request: Request, ctx: AuthContext = Depends(auth.owner)) -> Response:
    auth.check_csrf(request)
    resp = Response(status_code=204, headers={"HX-Redirect": "/dashboard/login"})
    resp.delete_cookie(auth.COOKIE, path="/dashboard")
    return resp


@router.get("", response_class=HTMLResponse)
async def page(request: Request) -> Response:
    got = await _owner_or_redirect(request)
    if isinstance(got, Response):
        return got
    db = get_db(request)
    async with db.write() as c:
        await audit(c, got.agent_id, "dashboard.view", None, {"ip": client_ip(request)})
    return render(
        request,
        "dashboard.html",
        groups=await agents_by_machine(db),
        rooms=await rooms_summary(db),
        messages=list(reversed(await recent_messages(db))),
        paused=await _paused(request),
        now=now(),
    )


@router.get("/fragments/agents", response_class=HTMLResponse)
async def agents_fragment(request: Request, ctx: AuthContext = Depends(auth.owner)) -> HTMLResponse:
    return render(request, "_agents.html", groups=await agents_by_machine(get_db(request)))


@router.get("/fragments/rooms", response_class=HTMLResponse)
async def rooms_fragment(request: Request, ctx: AuthContext = Depends(auth.owner)) -> HTMLResponse:
    return render(request, "_rooms.html", rooms=await rooms_summary(get_db(request)))


async def _set_pause(request: Request, ctx: AuthContext, paused: bool) -> HTMLResponse:
    auth.check_csrf(request)
    await Limits.set_paused(get_db(request), ctx.agent_id, paused)  # audits admin.pause/resume
    return render(request, "_pause.html", paused=await _paused(request))


@router.post("/pause", response_class=HTMLResponse)
async def pause(request: Request, ctx: AuthContext = Depends(auth.owner)) -> HTMLResponse:
    return await _set_pause(request, ctx, True)


@router.post("/resume", response_class=HTMLResponse)
async def resume(request: Request, ctx: AuthContext = Depends(auth.owner)) -> HTMLResponse:
    return await _set_pause(request, ctx, False)


@router.get("/stream")
async def stream(request: Request, ctx: AuthContext = Depends(auth.owner)) -> EventSourceResponse:
    """Live feed: every committed message in every room, as JSON (rendered with textContent)."""
    db = get_db(request)
    notifier = request.app.state.notifier
    async with db.write() as c:
        await audit(c, ctx.agent_id, "dashboard.stream", None, {"ip": client_ip(request)})
    tap = notifier.tap()

    async def events() -> AsyncIterator[dict[str, str]]:
        try:
            yield {"event": "hello", "data": json.dumps({"server_time": now()})}
            while True:
                if tap.overflowed and tap.queue.empty():
                    yield {"event": "lagging", "data": "{}"}  # events were dropped: reload
                    return
                try:
                    _type, data = await asyncio.wait_for(tap.queue.get(), RECHECK_S)
                except TimeoutError:
                    data = None
                # The cookie token may have been revoked since the stream opened.
                if not await _still_valid(db, ctx.token_id, ctx.agent_id):
                    return
                if data is None:
                    continue
                row = await db.fetchone(ENVELOPE_SELECT + " WHERE m.seq = ?", (data["seq"],))
                if row is not None:
                    yield {"event": "message", "data": json.dumps(_short(row))}
        finally:
            notifier.untap(tap)

    return EventSourceResponse(events(), ping=15, headers=SECURITY_HEADERS)
