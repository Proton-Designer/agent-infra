"""Agents page routes (CC-3). Owner cookie + CSRF exactly as the rest of the console; PRIVATE app only.

Destructive actions are two-step and enforced on the SERVER: a POST without `confirm=yes` only renders the confirm
panel and changes nothing. Both actions are audited with the owner as actor (the service writes `agent.revoke` /
`token.rotate`). A rotated token is shown ONCE in the response (Cache-Control: no-store) and stored nowhere."""

from __future__ import annotations

import re

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from hub.agents import personas, personas_requests
from hub.agents import service as agents
from hub.agents.label import owner_label
from hub.auth.audit import audit
from hub.auth.deps import AuthContext, get_db
from hub.auth.limiter import client_ip
from hub.config import get_settings
from hub.console import agents as view
from hub.console import confirm as step2
from hub.console import register, repairs, resources, service, stream_view
from hub.console.compress import Compressed
from hub.console.rules import pill_rows
from hub.console.teams_router import source
from hub.dashboard import auth
from hub.dashboard.router import _owner_or_redirect, _public_origin, render
from hub.domains.mode import board_mode
from hub.machines import service as machines
from hub.mcp import tool_lists
from hub.messages import forward, roles
from hub.oauth import families, slots
from hub.rooms.errors import HubError
from hub.trust import service as trust

router = APIRouter(
    prefix="/dashboard", tags=["console"], include_in_schema=False, route_class=Compressed
)
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,63}$")


def _id(agent_id: str) -> str:
    if not ID_RE.match(agent_id):
        raise HTTPException(404, detail={"code": "not_found", "message": "no such agent"})
    return agent_id


async def _chrome(request: Request, ctx: AuthContext) -> dict:
    bar = await service.status_bar(get_db(request), request.app.state, ctx.agent_id)
    return {
        "bar": bar,
        "paused": bar["paused"],
        "mode_rows": await pill_rows(request, get_db(request)),
        "active": "agents",
    }


async def _drawer(request: Request, agent_id: str, **extra: object) -> HTMLResponse:
    d = await view.drawer(get_db(request), agent_id)
    if d is None:
        raise HTTPException(404, detail={"code": "not_found", "message": "no such agent"})
    held = await roles.roles_of(get_db(request), agent_id) if roles.ON else None
    if held is not None:  # suggestions for "Give role": the roles that exist and it does not hold
        known = await get_db(request).fetchall("SELECT name FROM roles ORDER BY name")
        extra["role_options"] = [r["name"] for r in known if r["name"] not in held]
    extra["own"] = await _own(request, d["id"], d["kind"], d["tier"])
    extra["tool_list"] = await tool_lists.card(request.app.state, agent_id, d["kind"], d["tier"])
    reads = await forward.settings(get_db(request), agent_id)
    live = await get_db(request).fetchall(
        "SELECT id FROM agents WHERE revoked_at IS NULL AND inbox_to IS NULL AND send_only=0 AND id != ? AND id != 'selftest-echo' ORDER BY id",
        (agent_id,),
    )
    extra["reader_options"] = [r["id"] for r in live]
    return render(request, "console/_agent_drawer.html", d=d, held_roles=held, reads=reads, **extra)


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
        cards=await tool_lists.flag(request.app.state, await view.agent_cards(db)),
        src=source(request, got),
        repairs=await repairs.listed(db, source(request, got)),
        teams=await source(request, got).teams() if source(request, got).available else [],
        team_of=(await source(request, got).everyone_extra()).get("team_of", {}),
        chat=await _personas_data(request),
        resource_panels=await resources.panels(db),
        # HOME-STREAM: the live map moved here from Home; its data is his alone, and only with the new Home
        live_map=trust.is_owner(got)
        and await board_mode(db, request.app.state.settings.board) != "off"
        and await stream_view.on(db),
        **await _chrome(request, got),
    )


async def _personas_data(request: Request, **extra: object) -> dict[str, object] | None:
    """CHAT-PERSONAS: the section's rows, None while the flag is off."""
    if not personas.ON:
        return None
    db = get_db(request)
    asked = await personas_requests.waiting(db)
    return {
        "personas": await personas.listing(db),
        "doors": await personas.doors(db),
        "asked": asked,
        **extra,
    }


async def _personas_panel(request: Request, **extra: object) -> HTMLResponse:
    got = await _personas_data(request, **extra)
    if got is None:
        raise HTTPException(404, detail={"code": "not_found", "message": "HUB_CHAT_KEYS is off"})
    page = render(request, "console/_personas.html", chat=got)
    page.headers["Cache-Control"] = "no-store"  # a new key is in it, once
    return page


@router.post("/personas", response_class=HTMLResponse)
async def persona_new(
    request: Request,
    name: str = Form(max_length=40),
    door: str = Form(max_length=64),
    purpose: str = Form(default="", max_length=200),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    auth.check_csrf(request)
    if not personas.ON:
        return await _personas_panel(request)
    try:
        made = await personas.create(get_db(request), ctx.agent_id, name, door, purpose or None)
    except personas.PersonaError as e:
        return await _personas_panel(request, error=e.message)
    return await _personas_panel(request, made=made)


@router.post("/personas/requests/{request_id}/{answer}", response_class=HTMLResponse)
async def persona_answer(
    request_id: str, answer: str, request: Request, ctx: AuthContext = Depends(auth.owner)
) -> HTMLResponse:
    """CHAT-NAMES: the owner's one tap on a name a chat asked for."""
    auth.check_csrf(request)
    if not personas.ON:
        return await _personas_panel(request)
    try:
        await personas_requests.decide(get_db(request), ctx.agent_id, _id(request_id), answer)
    except (personas.PersonaError, agents.AgentError) as e:
        return await _personas_panel(request, error=e.message)
    return await _personas_panel(request)


@router.post("/personas/{agent_id}/rename", response_class=HTMLResponse)
async def persona_rename(
    agent_id: str,
    request: Request,
    display_name: str = Form(max_length=60),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    auth.check_csrf(request)
    if not personas.ON:
        return await _personas_panel(request)
    try:
        await personas.rename(get_db(request), ctx.agent_id, _id(agent_id), display_name)
    except personas.PersonaError as e:
        return await _personas_panel(request, error=e.message)
    return await _personas_panel(request)


@router.post("/personas/{agent_id}/revoke", response_class=HTMLResponse)
async def persona_revoke(
    agent_id: str, request: Request, ctx: AuthContext = Depends(auth.owner)
) -> HTMLResponse:
    auth.check_csrf(request)
    if not personas.ON:
        return await _personas_panel(request)
    try:
        await personas.revoke(get_db(request), ctx.agent_id, _id(agent_id))
    except (personas.PersonaError, agents.AgentError) as e:
        return await _personas_panel(request, error=e.message)
    return await _personas_panel(request)


@router.get("/fragments/agent-cards", response_class=HTMLResponse)
async def cards_fragment(request: Request, ctx: AuthContext = Depends(auth.owner)) -> HTMLResponse:
    return render(
        request,
        "console/_agent_groups.html",
        cards=await tool_lists.flag(request.app.state, await view.agent_cards(get_db(request))),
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


async def _own(request: Request, agent_id: str, kind: str, tier: str) -> dict[str, object] | None:
    """What an agent's page says of its connection: shared, being moved to an address of its own, or on it. None: not a cloud chat."""
    origin = _public_origin(request)
    if not origin or kind not in slots.KINDS or tier != "public":
        return None
    db = get_db(request)
    found = await slots.listing(db, origin, agent_id=agent_id)
    door = await db.fetchone(
        "SELECT p.door_id, d.display_name FROM personas p JOIN agents d ON d.id=p.door_id"
        " WHERE p.agent_id=? AND p.revoked_at IS NULL",
        (agent_id,),
    )
    if not (found or door) and not await db.fetchone(
        "SELECT 1 FROM oauth_grants WHERE agent_id=?", (agent_id,)
    ):
        return None  # it has never signed in through an app
    return {
        "slot": found[0] if found else None,
        "door": owner_label(door["door_id"], door["display_name"]) if door else "",
        "app": families.vendor(kind)[0],
        "brain": bool(request.app.state.settings.public_brain_url),
    }


async def _own_section(
    request: Request, agent_id: str, error: str | None = None, ct: str = ""
) -> HTMLResponse:
    a = await agents.get_agent(get_db(request), agent_id)
    if a is None:
        raise HTTPException(404, detail={"code": "not_found", "message": "no such agent"})
    own = await _own(request, a["id"], a["kind"], a["trust_tier"])
    if own is None:
        raise HTTPException(404, detail={"code": "not_found", "message": "not a cloud chat"})
    return render(
        request, "console/_agent_own.html", agent_id=a["id"], own=own, own_error=error, ct=ct
    )


@router.get("/agents/{agent_id}/own", response_class=HTMLResponse)
async def own_address(
    agent_id: str, request: Request, ctx: AuthContext = Depends(auth.owner)
) -> HTMLResponse:
    """The section by itself: the open page asks for it while a move is under way, so it says by itself when the new address works."""
    return await _own_section(request, _id(agent_id))


@router.post("/agents/{agent_id}/own", response_class=HTMLResponse)
async def own_address_new(
    agent_id: str, request: Request, ctx: AuthContext = Depends(auth.owner)
) -> HTMLResponse:
    """OWN-ADDRESS, step one: the agent gets a connector address of its own beside the way it speaks today."""
    auth.check_csrf(request)
    agent_id, error = _id(agent_id), None
    try:
        await slots.create_for(get_db(request), ctx.agent_id, agent_id)
    except slots.SlotError as e:
        error = str(e)
    return await _own_section(request, agent_id, error)


@router.post("/agents/{agent_id}/own/{step}", response_class=HTMLResponse)
async def own_address_step(
    agent_id: str,
    step: str,
    request: Request,
    confirm: str = Form(default="", max_length=5),
    ct: str = Form(default="", max_length=80),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    """OWN-ADDRESS, the other two: `close` the new address again, or `retire` the old way in (asked twice, as revoking is)."""
    auth.check_csrf(request)
    agent_id, db = _id(agent_id), get_db(request)
    found = await slots.listing(db, "", agent_id=agent_id)
    if step not in ("close", "retire"):
        raise HTTPException(404, detail={"code": "not_found", "message": "no such step"})
    if not found:  # a second tab, or the Security page
        return await _own_section(
            request, agent_id, "that address is no longer there: it was closed"
        )
    slug = found[0]["slug"]
    if step == "retire":
        if confirm != "yes":  # the first press never retires, also when it works from now on
            if why := slots.not_yet(found[0]):
                return await _own_section(request, agent_id, why)
            return await _own_section(
                request, agent_id, ct=step2.mint("retire", agent_id, ctx.agent_id)
            )
        if (v := step2.verdict(ct, "retire", agent_id, ctx.agent_id)) != "ok":
            await step2.denied(db, request, ctx.agent_id, "retire", agent_id, v)
            return await _own_section(request, agent_id, "that question had run out: press again")
    try:
        await (slots.finish_move if step == "retire" else slots.close)(
            db, ctx.agent_id, slug, request.app.state.notifier
        )
    except slots.SlotError as e:
        return await _own_section(request, agent_id, str(e))
    return await _own_section(request, agent_id)


@router.post("/agents/{agent_id}/roles", response_class=HTMLResponse)
async def change_role(
    agent_id: str,
    request: Request,
    role: str = Form(max_length=40),
    remove: str = Form(default="", max_length=3),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    """TASK-242: Ayman gives an agent a role, or takes it back (owner session and CSRF; the service checks it is him)."""
    auth.check_csrf(request)
    agent_id = _id(agent_id)
    if not roles.ON:
        raise HTTPException(404, detail={"code": "not_found", "message": "roles are off"})
    db, error = get_db(request), None
    name = role.strip().lower().removesuffix("@")
    try:
        if remove:
            await roles.remove(db, ctx, name, agent_id)
        else:
            await roles.grant(db, ctx, name, agent_id)
    except HubError as e:
        error = str(
            e.detail if isinstance(e.detail, str) else (e.detail or {}).get("message", "refused")
        )
    return await _drawer(request, agent_id, role_error=error)


@router.post("/agents/{agent_id}/inbox", response_class=HTMLResponse)
async def change_inbox(
    agent_id: str,
    request: Request,
    inbox_to: str = Form(default="", max_length=64),
    send_only: str = Form(default="", max_length=3),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    """SEND-ONLY-FORWARD: Ayman says who reads for an address that only sends (owner session and CSRF)."""
    auth.check_csrf(request)
    agent_id = _id(agent_id)
    error = None
    try:
        await forward.set_inbox(get_db(request), ctx.agent_id, agent_id, inbox_to, bool(send_only))
    except forward.ForwardError as e:
        error = str(e)
    return await _drawer(request, agent_id, inbox_error=error)


@router.post("/agents/{agent_id}/rename", response_class=HTMLResponse)
async def rename_connector(
    agent_id: str,
    request: Request,
    display_name: str = Form(max_length=60),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    """CONNECTOR-RENAME: Ayman changes the shown name of a connector agent (owner session and CSRF). Labels only."""
    auth.check_csrf(request)
    agent_id = _id(agent_id)
    error = None
    try:
        await agents.rename_connector(get_db(request), ctx.agent_id, agent_id, display_name)
    except agents.AgentError as e:
        error = e.message
    return await _drawer(request, agent_id, rename_error=error)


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


# ---------------------------------------------------------------- Register agent (TASK-184)
# docs/hub-agent-guide.md: the tailnet address of the hub's MCP endpoint (HUB_TAILNET_URL, read at start)
TAILNET_MCP = f"{get_settings().tailnet_url.rstrip('/')}/mcp"


def _hub_mcp_url(request: Request) -> str:
    """The address a local agent connects to: this console's own tailnet host when it was reached through one, else the documented one."""
    host = (request.headers.get("host") or "").split(":")[0].lower()
    if re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)*\.ts\.net", host):
        return f"https://{host}:8443/mcp"
    return TAILNET_MCP


async def _reg(request: Request, name: str, **kw: object) -> HTMLResponse:
    r = render(
        request,
        name,
        kinds=register.LOCAL_KINDS,
        tiers=register.TIERS,
        # the machines that report in; before the first report the two it began with
        machines=[*(await machines.names(get_db(request)) or dict(machines.KNOWN)), "other"],
        **kw,
    )
    r.headers["Cache-Control"] = "no-store"
    return r


@router.get("/agents/register", response_class=HTMLResponse)
async def register_drawer(request: Request, ctx: AuthContext = Depends(auth.owner)) -> HTMLResponse:
    teams = source(request, ctx).available
    return await _reg(
        request, "console/_register.html", step="choose", f=None, error="", teams=teams
    )


@router.get("/agents/register/local", response_class=HTMLResponse)
async def register_local(request: Request, ctx: AuthContext = Depends(auth.owner)) -> HTMLResponse:
    return await _reg(request, "console/_register_local.html", f=None, error="")


@router.get("/agents/register/cloud", response_class=HTMLResponse)
async def register_cloud(request: Request, ctx: AuthContext = Depends(auth.owner)) -> HTMLResponse:
    from hub.dashboard.router import _oauth_view

    st = request.app.state
    origin = _public_origin(request)
    oauth = (
        await _oauth_view(get_db(request), allow=st.settings.oauth_auto_approve, origin=origin)
        if st.settings.public_oauth_enabled
        else None
    )
    return await _reg(
        request,
        "console/_register_cloud.html",
        origin=origin,
        mcp_url=f"{origin}/mcp" if origin else "",
        oauth=oauth,
        vendors=register.VENDORS,
    )


@router.post("/agents/register", response_class=HTMLResponse)
async def register_create(
    request: Request,
    id: str = Form(default="", max_length=80),
    display_name: str = Form(default="", max_length=120),
    kind: str = Form(default="", max_length=40),
    tier: str = Form(default="local", max_length=20),
    machine: str = Form(default="", max_length=64),
    purpose: str = Form(default="", max_length=600),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    auth.check_csrf(request)
    typed = dict(
        id=id, display_name=display_name, kind=kind, tier=tier, machine=machine, purpose=purpose
    )
    form, error = register.validate(id, display_name, kind, tier, machine, purpose)
    if form is None:
        return await _reg(request, "console/_register_local.html", f=None, error=error, v=typed)
    db = get_db(request)
    try:
        made = await agents.create_permanent(
            db,
            ctx.agent_id,
            id=form.id,
            kind=form.kind,
            tier=form.tier,
            scopes=register.default_scopes(form.tier),
            display_name=form.display_name or None,
            machine=form.machine or None,
            agent_card={"purpose": form.purpose} if form.purpose else None,
            wake_policy=request.app.state.wake_policy,
        )
    except agents.AgentError as e:
        msg = "That id is already taken." if e.status == 409 else e.message
        return await _reg(request, "console/_register_local.html", f=None, error=msg, v=typed)
    async with db.write() as c:
        await audit(
            c,
            ctx.agent_id,
            "console.agent_create",
            form.id,
            {"kind": form.kind, "tier": form.tier, "ip": client_ip(request)},
        )
    return await _reg(
        request,
        "console/_register_done.html",
        f=form,
        token=made.token,
        expires=made.expires_at,
        snip=register.snippet(_hub_mcp_url(request), form.id),
    )
