"""EVIDENCE-GATES: the owner's gate switches on the Rules page. Owner cookie + CSRF, private app only."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse

from hub.auth.deps import AuthContext, get_db
from hub.dashboard import auth
from hub.dashboard.router import render
from hub.gates import api as gates_api
from hub.gates import service as gates

router = APIRouter(prefix="/dashboard", tags=["console"], include_in_schema=False)


async def data(request: Request, **extra: object) -> dict[str, Any] | None:
    """The section's rows, None while the flag is off."""
    if not gates.ON:
        return None
    db = get_db(request)
    agents = await db.fetchall(
        "SELECT id FROM agents WHERE revoked_at IS NULL AND kind NOT IN ('human','system') ORDER BY id"
    )
    return {
        "gates": await gates.overview(db, gates_api.since(24)),
        "agents": [r["id"] for r in agents],
        "modes": gates.MODES,
        **extra,
    }


@router.post("/gates/mode", response_class=HTMLResponse)
async def set_mode(
    request: Request,
    gate: str = Form(max_length=40),
    mode: str = Form(max_length=10),
    agent: str = Form(default="", max_length=64),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    auth.check_csrf(request)
    if not gates.ON:
        raise HTTPException(
            404, detail={"code": "not_found", "message": "HUB_EVIDENCE_GATES is off"}
        )
    try:
        await gates.set_mode(get_db(request), ctx.agent_id, gate, mode, agent)
    except gates.GateError as e:
        return render(request, "console/_gates.html", gd=await data(request, error=str(e)))
    return render(request, "console/_gates.html", gd=await data(request, saved=gate))
