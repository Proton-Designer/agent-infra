"""Agents page routes (CC-3). Owner cookie + CSRF exactly as the rest of the console; PRIVATE app only.

Destructive actions are two-step and enforced on the SERVER: a POST without `confirm=yes` only renders the confirm
panel and changes nothing. Both actions are audited with the owner as actor (the service writes `agent.revoke` /
`token.rotate`). A rotated token is shown ONCE in the response (Cache-Control: no-store) and stored nowhere."""

from __future__ import annotations

import re

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from hub.agents import service as agents
from hub.auth.audit import audit
from hub.auth.deps import AuthContext, get_db
from hub.auth.limiter import client_ip
from hub.console import agents as view
from hub.console import confirm as step2
from hub.console import service
from hub.console.teams_router import source
from hub.dashboard import auth
from hub.dashboard.router import _owner_or_redirect, render

router = APIRouter(prefix="/dashboard", tags=["console"], include_in_schema=False)
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,63}$")


def _id(agent_id: str) -> str:
    if not ID_RE.match(agent_id):
        raise HTTPException(404, detail={"code": "not_found", "message": "no such agent"})
    return agent_id


async def _chrome(request: Request, ctx: AuthContext) -> dict:
    bar = await service.status_bar(get_db(request), request.app.state, ctx.agent_id)
    return {"bar": bar, "paused": bar["paused"], "active": "agents"}


async def _drawer(request: Request, agent_id: str, **extra: object) -> HTMLResponse:
    d = await view.drawer(get_db(request), agent_id)
    if d is None:
        raise HTTPException(404, detail={"code": "not_found", "message": "no such agent"})
    return render(request, "console/_agent_drawer.html", d=d, **extra)


@router.get("/agents", response_class=HTMLResponse)
async def agents_page(request: Request) -> Response:
    got = await _owner_or_redirect(request)
    if isinstance(got, Response):
        return got
    db = get_db(request)
    async with db.write() as c:
        await audit(c, got.agent_id, "dashboard.view", "agents", {"ip": client_ip(request)})
    return render(
        request,
        "console/agents.html",
        cards=await view.agent_cards(db),
        src=source(request, got),
        team_of=(await source(request, got).everyone_extra()).get("team_of", {}),
        **await _chrome(request, got),
    )


@router.get("/fragments/agent-cards", response_class=HTMLResponse)
async def cards_fragment(request: Request, ctx: AuthContext = Depends(auth.owner)) -> HTMLResponse:
    return render(
        request,
        "console/_agent_groups.html",
        cards=await view.agent_cards(get_db(request)),
        team_of=(await source(request, ctx).everyone_extra()).get("team_of", {}),
    )


@router.get("/agents/{agent_id}/drawer", response_class=HTMLResponse)
async def drawer(
    agent_id: str, request: Request, ctx: AuthContext = Depends(auth.owner)
) -> HTMLResponse:
    agent_id = _id(agent_id)
    async with get_db(request).write() as c:  # message snippets are shown: the view is audited
        await audit(c, ctx.agent_id, "console.agent_view", agent_id, {"ip": client_ip(request)})
    return await _drawer(request, agent_id)


def _guard(agent_id: str, action: str) -> None:
    if agent_id in agents.PROTECTED_IDS:
        raise HTTPException(
            403,
            detail={
                "code": "forbidden",
                "message": f"{agent_id} cannot be {action} here"
                + (" (use `hub token rotate`)" if action == "rotated" else ""),
            },
        )


def _confirm_panel(request: Request, action: str, agent_id: str, ctx: AuthContext) -> HTMLResponse:
    return render(
        request,
        "console/_agent_confirm.html",
        action=action,
        agent_id=agent_id,
        ct=step2.mint(action, agent_id, ctx.agent_id),
        effect=view.plumbing_effect(agent_id, action),
    )


@router.post("/agents/{agent_id}/revoke", response_class=HTMLResponse)
async def revoke(
    agent_id: str,
    request: Request,
    confirm: str = Form(default="", max_length=5),
    ct: str = Form(default="", max_length=80),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    auth.check_csrf(request)
    agent_id = _id(agent_id)
    _guard(agent_id, "revoked")
    db = get_db(request)
    if await agents.get_agent(db, agent_id) is None:
        raise HTTPException(404, detail={"code": "not_found", "message": "no such agent"})
    if confirm != "yes":  # step one: nothing changes
        return _confirm_panel(request, "revoke", agent_id, ctx)
    v = step2.verdict(ct, "revoke", agent_id, ctx.agent_id)
    if v != "ok":  # a confirm without the token this server minted for THIS panel: nothing changes
        await step2.denied(db, request, ctx.agent_id, "revoke", agent_id, v)
        if v == "used":
            return render(request, "console/_confirm_used.html")
        return _confirm_panel(request, "revoke", agent_id, ctx)
    try:
        ids = await agents.revoke(db, ctx.agent_id, agent_id)
    except agents.AgentError as e:
        raise HTTPException(e.status, detail={"code": e.code, "message": e.message}) from None
    return render(request, "console/_agent_done.html", agent_id=agent_id, revoked=len(ids))


@router.post("/agents/{agent_id}/rotate", response_class=HTMLResponse)
async def rotate(
    agent_id: str,
    request: Request,
    confirm: str = Form(default="", max_length=5),
    ct: str = Form(default="", max_length=80),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    auth.check_csrf(request)
    agent_id = _id(agent_id)
    _guard(
        agent_id, "rotated"
    )  # the owner's own token is rotated with the CLI, never from the cookie it signs
    db = get_db(request)
    if await agents.get_agent(db, agent_id) is None:
        raise HTTPException(404, detail={"code": "not_found", "message": "no such agent"})
    if confirm != "yes":
        return _confirm_panel(request, "rotate", agent_id, ctx)
    v = step2.verdict(ct, "rotate", agent_id, ctx.agent_id)
    if v != "ok":
        await step2.denied(db, request, ctx.agent_id, "rotate", agent_id, v)
        if (
            v == "used"
        ):  # a double submit: the first request already rotated and shows the token ONCE; never swap it away
            r = render(request, "console/_confirm_used.html")
            r.headers["HX-Reswap"] = "none"
            return r
        return _confirm_panel(request, "rotate", agent_id, ctx)
    try:
        made = await agents.rotate_token(db, ctx.agent_id, agent_id)
    except agents.AgentError as e:
        raise HTTPException(e.status, detail={"code": e.code, "message": e.message}) from None
    return render(
        request,
        "console/_token_once.html",
        agent_id=agent_id,
        token=made.token,
        expires=made.expires_at,
    )
