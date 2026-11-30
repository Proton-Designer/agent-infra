"""Brain and Security pages (CC-6). Owner cookie + CSRF like the rest of the console; PRIVATE app only.
State-changing routes (exposure re-check, ring/bridge kill switches) are CSRF-checked and audited with the owner as
actor; turning something OFF is two-step enforced on the server (`confirm=yes`), turning it back on is immediate."""

from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response

from hub.auth.audit import audit
from hub.auth.deps import AuthContext, get_db
from hub.auth.limiter import client_ip
from hub.console import agents as agents_view
from hub.console import brain, dod, security, service
from hub.console import confirm as step2
from hub.console.compress import Compressed
from hub.console.rules import pill_rows
from hub.dashboard import auth
from hub.dashboard.router import _oauth_view, _owner_or_redirect, _paused, render

# The graph libraries (vendored 3d-force-graph / force-graph) position their own elements with style attributes, which the default
# policy blocks. Only STYLES are relaxed, and only on this page: scripts stay `self` (no inline, no eval), as do connections and frames.
BRAIN_CSP = "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; frame-ancestors 'none'; base-uri 'none'"

router = APIRouter(
    prefix="/dashboard", tags=["console"], include_in_schema=False, route_class=Compressed
)


async def _chrome(request: Request, ctx: AuthContext, active: str) -> dict:
    bar = await service.status_bar(get_db(request), request.app.state, ctx.agent_id)
    return {
        "bar": bar,
        "paused": bar["paused"],
        "mode_rows": await pill_rows(request, get_db(request)),
        "active": active,
    }


async def _librarian(db: Any) -> dict | None:
    """The Brain librarian agent (TASK-097/098), if it exists: presence only."""
    row = await db.fetchone(
        "SELECT a.id, COALESCE(p.status,'offline') AS status, p.heartbeat_at AS seen FROM agents a"
        " LEFT JOIN presence p ON p.agent_id=a.id WHERE a.id='librarian' AND a.revoked_at IS NULL"
    )
    if row is None:
        return None
    return {"status": row["status"], "seen": service.ago(row["seen"]) if row["seen"] else "never"}


async def _brain_ctx(request: Request) -> dict:
    snap = await brain.view_of(request.app.state).snapshot()
    return {
        "librarian": await _librarian(get_db(request)),
        "snap": snap,
        "reason_text": brain.REASONS.get(snap["reason"] or "", ""),
        "neo4j_url": brain.neo4j_browser_url(),
    }


@router.get("/brain", response_class=HTMLResponse)
async def brain_page(request: Request) -> Response:
    got = await _owner_or_redirect(request)
    if isinstance(got, Response):
        return got
    async with get_db(request).write() as c:
        await audit(c, got.agent_id, "dashboard.view", "brain", {"ip": client_ip(request)})
    resp = render(
        request,
        "console/brain.html",
        **await _brain_ctx(request),
        **await _chrome(request, got, "brain"),
    )
    resp.headers["Content-Security-Policy"] = BRAIN_CSP
    return resp


@router.get("/brain/search", response_class=HTMLResponse)
async def brain_search(
    request: Request, q: str = "", ctx: AuthContext = Depends(auth.owner)
) -> HTMLResponse:
    """Search the Brain from the console (titles and pointers only). Owner only; the query is audited as a length, never its text."""
    res = await brain.view_of(request.app.state).search(q[:200])
    async with get_db(request).write() as c:
        await audit(
            c, ctx.agent_id, "console.brain_search", None, {"len": len(q.strip()), "ok": res["ok"]}
        )
    return render(
        request,
        "console/_brain_search.html",
        res=res,
        reason_text=brain.REASONS.get(res["reason"] or "", ""),
    )


@router.get("/fragments/brain", response_class=HTMLResponse)
async def brain_fragment(request: Request, ctx: AuthContext = Depends(auth.owner)) -> HTMLResponse:
    return render(request, "console/_brain.html", **await _brain_ctx(request))


async def _security_ctx(request: Request, f: dict[str, str] | None = None) -> dict:
    db, st = get_db(request), request.app.state
    oauth = (
        await _oauth_view(db, allow=st.settings.oauth_auto_approve)
        if st.settings.public_oauth_enabled
        else None
    )
    toks, svcs = await security.tokens_view(db), await agents_view.service_rows(db)
    exp, dview = security.exposure_view(st), await dod.dod_view(db, st)
    mt = service.newest_backup(st.settings.db_path)
    return {
        "tokens": toks,
        "services": svcs,
        "access": security.access_rows(toks, svcs, await security.stale_wakes(db)),
        "tiles": security.tiles(
            paused=await _paused(request),
            exposure=exp,
            dod=dview,
            backup_age_s=(time.time() - mt) if mt else None,
            pending=len(oauth["pending"]) if oauth else None,
        ),
        "audit": await security.audit_view(db, f or security.audit_filters("", "", "", "")),
        "exposure": security.exposure_view(st),
        "dod": await dod.dod_view(db, st),
        "toggles": await security.toggles_view(db, st),
        "oauth_enabled": st.settings.public_oauth_enabled,
        "oauth": await _oauth_view(db, allow=st.settings.oauth_auto_approve)
        if st.settings.public_oauth_enabled
        else None,
    }


@router.get("/security", response_class=HTMLResponse)
async def security_page(request: Request) -> Response:
    got = await _owner_or_redirect(request)
    if isinstance(got, Response):
        return got
    async with get_db(request).write() as c:
        await audit(c, got.agent_id, "dashboard.view", "security", {"ip": client_ip(request)})
    return render(
        request,
        "console/security.html",
        **await _security_ctx(request),
        **await _chrome(request, got, "security"),
    )


@router.get("/fragments/audit", response_class=HTMLResponse)
async def audit_fragment(
    request: Request,
    actor: str = Query(default="", max_length=64),
    action: str = Query(default="", max_length=40),
    ok: str = Query(default="", max_length=3),
    before: str = Query(default="", max_length=40),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    f = security.audit_filters(actor, action, ok, before)
    return render(
        request, "console/_audit.html", audit=await security.audit_view(get_db(request), f)
    )


@router.get("/fragments/toggles", response_class=HTMLResponse)
async def toggles_fragment(
    request: Request, ctx: AuthContext = Depends(auth.owner)
) -> HTMLResponse:
    return render(
        request,
        "console/_toggles.html",
        toggles=await security.toggles_view(get_db(request), request.app.state),
    )


@router.post("/security/exposure/run", response_class=HTMLResponse)
async def exposure_run(request: Request, ctx: AuthContext = Depends(auth.owner)) -> HTMLResponse:
    auth.check_csrf(request)
    w = getattr(request.app.state, "exposure_watch", None)
    if w is None:
        raise HTTPException(
            409, detail={"code": "off", "message": "the exposure watch is not running in this hub"}
        )
    ok = await w.tick()
    async with get_db(request).write() as c:
        await audit(
            c,
            ctx.agent_id,
            "console.exposure_check",
            None,
            {"ip": client_ip(request), "ok": bool(ok)},
        )
    return render(
        request, "console/_exposure.html", exposure=security.exposure_view(request.app.state)
    )


@router.post("/security/toggle/{name}", response_class=HTMLResponse)
async def toggle(
    name: str,
    request: Request,
    state: str = Form(max_length=3),
    confirm: str = Form(default="", max_length=5),
    ct: str = Form(default="", max_length=80),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    auth.check_csrf(request)
    if name not in security.TOGGLES or state not in ("on", "off"):
        raise HTTPException(404, detail={"code": "not_found", "message": "no such switch"})
    db = get_db(request)
    row = next(t for t in await security.toggles_view(db, request.app.state) if t["name"] == name)
    if not row["configured"]:
        raise HTTPException(
            409,
            detail={
                "code": "not_configured",
                "message": f"{row['label']} is not enabled in this hub (env)",
            },
        )
    if state == "off":
        v = step2.verdict(ct, "toggle-off", name, ctx.agent_id) if confirm == "yes" else "none"
        if (
            v != "ok"
        ):  # step one, or a confirm without the token minted for THIS panel: nothing changes
            if confirm == "yes":
                await step2.denied(db, request, ctx.agent_id, "toggle-off", name, v)
            if (
                v == "used"
            ):  # a double submit: show the current switches plus a note, not a fresh panel
                return render(
                    request,
                    "console/_toggles.html",
                    toggles=await security.toggles_view(db, request.app.state),
                    note="That confirmation was already used: nothing changed.",
                )
            return render(
                request,
                "console/_toggle_confirm.html",
                t=row,
                ct=step2.mint("toggle-off", name, ctx.agent_id),
            )
    # the switch and its audit row commit together (TASK-065)
    await security.set_toggle(
        db, name, state == "off", (ctx.agent_id, {"ip": client_ip(request), "state": state})
    )
    return render(
        request, "console/_toggles.html", toggles=await security.toggles_view(db, request.app.state)
    )
