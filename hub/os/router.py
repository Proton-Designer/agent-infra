"""Agent OS entry (TASK-104): /os, /os/login (PIN), the home-screen manifest and icons. Lives on the hub app and is reached
on the PUBLIC host through the public app's passthrough (hub/public/app.py). The console itself stays under /dashboard."""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Form, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from hub.agents import service as agents
from hub.auth.audit import audit
from hub.auth.deps import get_db
from hub.auth.limiter import client_ip
from hub.dashboard import auth
from hub.dashboard.router import render, safe_next
from hub.os import icons, pin

router = APIRouter(prefix="/os", tags=["os"], include_in_schema=False)

MANIFEST: dict[str, Any] = {
    "name": "Agent OS",
    "short_name": "Agent OS",
    "description": "Your agents, chats, work and Brain in one place",
    "start_url": "/dashboard",
    "scope": "/",
    "display": "standalone",
    "background_color": "#0b0d12",
    "theme_color": "#0b0d12",
    "icons": [
        {"src": "/os/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
        {"src": "/os/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
        {"src": "/os/icon.svg", "sizes": "any", "type": "image/svg+xml"},
    ],
}


def _login(
    request: Request, *, error: str | None = None, status: int = 200, wait: int = 0, then: str = ""
) -> HTMLResponse:
    resp = render(request, "os_login.html", error=error, wait=wait, then=safe_next(then))
    resp.status_code = status
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.get("")
async def entry(request: Request) -> Response:
    # a visitor with a console cookie goes to the console (it validates the token); everyone else to the PIN page
    target = "/dashboard" if request.cookies.get(auth.COOKIE) else "/os/login"
    return RedirectResponse(target, status_code=303)


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request, then: str = Query("", alias="next")) -> HTMLResponse:
    unset = not await pin.has_pin(get_db(request))
    return _login(
        request,
        error="No PIN is set yet: on the Mini run  scripts/prod.sh hub os-pin set"
        if unset
        else None,
        then=then,
    )


@router.post("/login")
async def login(
    request: Request,
    pin_value: str = Form("", alias="pin", max_length=32),
    then: str = Form("", alias="next"),
) -> Response:
    auth.check_csrf(request, htmx=False)
    db = get_db(request)
    ip = client_ip(request)
    verdict = await pin.check(db, ip, pin_value.strip())
    if verdict == "locked":
        wait = await pin.locked_for(db, ip)
        async with db.write() as c:
            await audit(c, None, "os.login_locked", None, {"ip": ip})
        return _login(
            request,
            error=f"Too many tries. Try again in {max(1, wait // 60 + 1)} min.",
            status=429,
            wait=wait,
            then=then,
        )
    if verdict == "unset":
        return _login(
            request,
            error="No PIN is set yet: on the Mini run  scripts/prod.sh hub os-pin set",
            status=503,
            then=then,
        )
    if verdict != "ok":
        async with db.write() as c:
            await audit(c, None, "os.login_failed", None, {"ip": ip})
        return _login(request, error="That PIN is not right.", status=401, then=then)
    created = await agents.issue_extra_token(db, "os-pin", "ayman", pin.SESSION_TTL_S)
    async with db.write() as c:
        await audit(c, "ayman", "os.login", None, {"ip": ip})
    resp = RedirectResponse(safe_next(then) or "/dashboard", status_code=303)
    secure = request.headers.get("x-forwarded-proto") == "https" and auth._peer_is_loopback(request)
    resp.set_cookie(
        auth.COOKIE, created.token, max_age=pin.SESSION_TTL_S, httponly=True,
        samesite="lax", secure=secure, path="/dashboard",
    )  # fmt: skip
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.get("/manifest.webmanifest")
async def manifest() -> Response:
    return Response(
        json.dumps(MANIFEST),
        media_type="application/manifest+json",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@router.get("/icon.svg")
async def icon_svg() -> Response:
    return Response(
        icons.SVG, media_type="image/svg+xml", headers={"Cache-Control": "public, max-age=86400"}
    )


@router.get("/icon-{size}.png")
async def icon_png(size: int) -> Response:
    if size not in (180, 192, 512):
        return JSONResponse({"error": "not_found"}, 404)
    return Response(
        icons.png(size), media_type="image/png", headers={"Cache-Control": "public, max-age=86400"}
    )
