"""TASK-236 routes of the Brain tab: owner cookie + CSRF, private app only."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from hub.auth.deps import AuthContext, get_db
from hub.console import brain_health as bh
from hub.dashboard import auth
from hub.dashboard.router import render
from hub.db.audit import audit

router = APIRouter(prefix="/dashboard/brain", tags=["console"], include_in_schema=False)


@router.get("/health", response_class=HTMLResponse)
async def health(request: Request, ctx: AuthContext = Depends(auth.owner)) -> HTMLResponse:
    raw, why = await bh.call(request.app.state, "GET", "/admin/health")
    return render(
        request, "console/_brain_health.html", h=bh.shape_health(raw) if raw else None, why=why
    )


async def _findings(request: Request, kind: str, state: str, note: str = "") -> HTMLResponse:
    state = state if state in bh.STATES else "open"
    raw, why = await bh.call(request.app.state, "GET", "/admin/findings", kind=kind, state=state)
    return render(
        request, "console/_brain_findings.html", f=bh.shape_findings(raw) if raw else None, why=why,
        kind=kind, state=state, states=bh.STATES, note=note,
    )  # fmt: skip


@router.get("/findings", response_class=HTMLResponse)
async def findings(
    request: Request,
    kind: str = Query(default="", max_length=40),
    state: str = Query(default="open", max_length=12),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    return await _findings(request, kind, state)


@router.post("/findings/{finding_id}/dismiss", response_class=HTMLResponse)
async def dismiss(
    request: Request,
    finding_id: str,
    kind: str = Query(default="", max_length=40),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    auth.check_csrf(request)
    if not bh.valid_finding(finding_id):
        raise HTTPException(404, "no such finding")
    done, why = await bh.call(request.app.state, "POST", f"/admin/findings/{finding_id}/dismiss")
    async with get_db(request).write() as c:
        await audit(c, ctx.agent_id, "brain.finding.dismiss", finding_id, None, ok=done is not None)
    note = (
        "Dismissed. It comes back only if what it found changes."
        if done
        else f"Not dismissed. {why}"
    )
    return await _findings(request, kind, "open", note)
