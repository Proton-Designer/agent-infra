"""TASK-236 routes of the Brain tab: owner cookie + CSRF, private app only."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from hub.agents.label import owner_label
from hub.auth.deps import AuthContext, get_db
from hub.console import brain_health as bh
from hub.console.compress import Compressed
from hub.console.text import clean
from hub.dashboard import auth
from hub.dashboard.router import render
from hub.db.audit import audit

router = APIRouter(
    prefix="/dashboard/brain", tags=["console"], include_in_schema=False, route_class=Compressed
)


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


async def _proposals(request: Request, note: str = "") -> HTMLResponse:
    """TASK-246."""
    raw, why = await bh.call(request.app.state, "GET", "/admin/proposals")
    if why == bh.OFF["off"]:
        why = "Proposals are off (BRAIN_PROPOSALS=1 and BRAIN_ADMIN_VIEWS=1 on brain-mcp turn them on)."
    labels: dict[str, str] = {}
    if raw:
        db = get_db(request)
        for p in raw.get("proposals") or []:
            author = str(p.get("author") or "") if isinstance(p, dict) else ""
            row = await db.fetchone("SELECT display_name FROM agents WHERE id=?", (author,))
            if row is not None:
                labels[author] = owner_label(author, row["display_name"])
    return render(
        request, "console/_brain_proposals.html",
        p=bh.shape_proposals(raw, labels) if raw else None, why=why, note=note,
    )  # fmt: skip


@router.get("/proposals", response_class=HTMLResponse)
async def proposals(request: Request, ctx: AuthContext = Depends(auth.owner)) -> HTMLResponse:
    return await _proposals(request)


@router.post("/proposals/{proposal_id}/{verb}", response_class=HTMLResponse)
async def decide_proposal(
    request: Request, proposal_id: str, verb: str, ctx: AuthContext = Depends(auth.owner)
) -> HTMLResponse:
    auth.check_csrf(request)
    if verb not in ("accept", "reject") or not bh.valid_finding(proposal_id):  # same id shape
        raise HTTPException(404, "no such proposal")
    done, why = await bh.call(request.app.state, "POST", f"/admin/proposals/{proposal_id}/{verb}")
    async with get_db(request).write() as c:
        await audit(
            c, ctx.agent_id, f"brain.proposal.{verb}", proposal_id, None, ok=done is not None
        )
    if done is None:
        note = f"Nothing changed. {why}"
    elif verb == "accept":
        note = "Accepted. The librarian applies it if the note has not changed since."
    else:
        note = "Rejected."
    return await _proposals(request, note)


async def _company(request: Request, note: str = "") -> HTMLResponse:
    """Item 30: the marked notes he has not answered for. Off (no such route at brain-mcp) shows nothing at all."""
    raw, why = await bh.call(request.app.state, "GET", "/admin/company")
    rows = [
        {"id": str(r.get("id") or ""), "title": clean(r.get("title") or "?", 120), "doubtful": r.get("doubtful") is True}
        for r in (raw or {}).get("waiting") or []
        if isinstance(r, dict) and bh.valid_note(str(r.get("id") or ""))
    ]  # fmt: skip
    return render(
        request, "console/_brain_company.html", off=why == bh.OFF["off"], why=why, note=note,
        c={"rows": rows, "offered": int(raw.get("offered") or 0), "kept": int(raw.get("kept") or 0)} if raw else None,
    )  # fmt: skip


@router.get("/company", response_class=HTMLResponse)
async def company(request: Request, ctx: AuthContext = Depends(auth.owner)) -> HTMLResponse:
    return await _company(request)


@router.post("/company/{note_id}/{answer}", response_class=HTMLResponse)
async def answer_company(
    request: Request, note_id: str, answer: str, ctx: AuthContext = Depends(auth.owner)
) -> HTMLResponse:
    auth.check_csrf(request)
    if answer not in ("offer", "keep") or not bh.valid_note(note_id):
        raise HTTPException(404, "no such note")
    done, why = await bh.call(request.app.state, "POST", f"/admin/company/{note_id}/{answer}")
    async with get_db(request).write() as c:
        await audit(c, ctx.agent_id, f"brain.company.{answer}", note_id, None, ok=done is not None)
    if done is None:
        said = f"Nothing changed. {why}"
    else:
        said = "Offered." if answer == "offer" else "Kept back."
    return await _company(request, said)
