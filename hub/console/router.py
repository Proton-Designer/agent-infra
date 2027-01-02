"""Control Center pages (docs/70-control-center.md). Owner cookie auth and CSRF exactly as the dashboard's;
mounted on the PRIVATE app only (hub/app.py), never on the public one."""

from __future__ import annotations

import logging
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from hub.agents.label import plain
from hub.auth.audit import audit
from hub.auth.deps import AuthContext, get_db
from hub.auth.limiter import client_ip
from hub.console import (
    brain,
    channels,
    chat,
    machines,
    plan_meter,
    resources,
    search,
    service,
    timefmt,
)
from hub.console.compress import Compressed
from hub.console.rules import pill_rows
from hub.dashboard import auth
from hub.dashboard.router import _owner_or_redirect, live_row, render
from hub.domains.mode import board_mode
from hub.limits import get_limits
from hub.machines import service as machine_service
from hub.messages import service as messages
from hub.rooms import service as rooms
from hub.rooms.errors import HubError
from hub.rooms.service import dm_room_id
from hub.teams import common as teams_common
from hub.teams import sleep
from hub.trust import service as trust

log = logging.getLogger(__name__)
router = APIRouter(
    prefix="/dashboard", tags=["console"], include_in_schema=False, route_class=Compressed
)


async def _chrome(
    request: Request, ctx: AuthContext, active: str = "overview", needs: list | None = None
) -> dict:
    bar = await service.status_bar(get_db(request), request.app.state, ctx.agent_id, needs)
    return {
        "bar": bar,
        "paused": bar["paused"],
        "mode_rows": await pill_rows(request, get_db(request)),
        "active": active,
    }


@router.get("", response_class=HTMLResponse)
async def overview_page(request: Request) -> Response:
    got = await _owner_or_redirect(request)
    if isinstance(got, Response):
        return got
    db = get_db(request)
    async with db.write() as c:
        await audit(c, got.agent_id, "dashboard.view", "overview", {"ip": client_ip(request)})
    from hub.console.home_page import _mentionable, home_data, latest_reply

    chrome = await _chrome(request, got, "overview")
    if await board_mode(db, request.app.state.settings.board) == "on" and trust.is_owner(got):
        # the new Home is the page (docs/board/DESIGN-B.md)
        from hub.console import home_next_router

        data = await home_next_router.page_context(request, got)
        home_next_router.say_count(chrome["bar"], data["b"]["count"])
        return render(request, "console/home/page.html", **data, **chrome)
    try:  # the page carries its first content; if building it fails, the page still opens and the regions fetch it themselves
        h = await home_data(request, got)
        reply = await latest_reply(db, got.agent_id)
        chrome["bar"]["needs"] = h["needs"]["card"][
            "count"
        ]  # the nav badge says what the card says
    except Exception:
        log.exception("home: first content not rendered")
        h, reply = None, None
    return render(
        request,
        "console/overview.html",
        mentionable=await _mentionable(db),
        h=h,
        reply=reply,
        **chrome,
    )


@router.get("/fragments/statusbar", response_class=HTMLResponse)
async def statusbar_fragment(
    request: Request, ctx: AuthContext = Depends(auth.owner)
) -> HTMLResponse:
    return render(request, "console/_statusbar.html", **await _chrome(request, ctx))


@router.get("/fragments/side-plan", response_class=HTMLResponse)
async def side_plan_fragment(
    request: Request, ctx: AuthContext = Depends(auth.owner)
) -> HTMLResponse:
    """The two Claude plans in the left menu, on every page; a press shows the whole plan box."""
    settings = request.app.state.settings
    zone = ZoneInfo(timefmt.zone_of(settings))
    plan = await plan_meter.meters(get_db(request), request.app.state, zone)
    return render(request, "console/_side_plan.html", plan=plan)


@router.get("/fragments/machines", response_class=HTMLResponse)
async def machines_fragment(
    request: Request, ctx: AuthContext = Depends(auth.owner)
) -> HTMLResponse:
    """TASK-203: the MACHINES rows of the left menu (and the More sheet on phones) with each machine's popover content."""
    return render(request, "console/_machines.html", machines=await machines.rows(get_db(request)))


@router.post("/resources/{host}/pause", response_class=HTMLResponse)
async def resources_pause(
    host: str,
    request: Request,
    paused: str = Form(default="", max_length=1),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    """RM-7: Pause or Resume the resource manager of one machine. The machine takes the order within seconds."""
    auth.check_csrf(request)
    if paused not in ("0", "1") or not teams_common.HOST.match(host):
        raise HTTPException(422, detail={"code": "bad_request", "message": "bad pause order"})
    await machine_service.order_pause(get_db(request), host, paused == "1", ctx.agent_id)
    return await resources_fragment(request, ctx)


@router.get("/fragments/resources", response_class=HTMLResponse)
async def resources_fragment(
    request: Request, ctx: AuthContext = Depends(auth.owner)
) -> HTMLResponse:
    """RM-1b: the resource panel on the Agents page."""
    return render(
        request, "console/_resources.html", resource_panels=await resources.panels(get_db(request))
    )


async def _sleep_setting(
    request: Request, kind: str, ident: str, saved: bool = False
) -> HTMLResponse:
    got = await sleep.setting(get_db(request), kind, ident) if kind in ("agent", "team") else None
    if got is None:
        raise HTTPException(404, detail={"code": "not_found", "message": "no such agent or team"})
    return render(
        request, "console/_sleep_setting.html", kind=kind, ident=ident, saved=saved, **got
    )


@router.get("/sleep/{kind}/{ident}", response_class=HTMLResponse)
async def sleep_setting(
    kind: str, ident: str, request: Request, ctx: AuthContext = Depends(auth.owner)
) -> HTMLResponse:
    """RM-6: "always on" or "sleeps when idle", of one agent or one team."""
    return await _sleep_setting(request, kind, ident)


@router.post("/sleep/{kind}/{ident}", response_class=HTMLResponse)
async def sleep_save(
    kind: str,
    ident: str,
    request: Request,
    mode: str = Form(default="", max_length=10),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    auth.check_csrf(request)
    await _sleep_setting(request, kind, ident)  # 404 before anything is written
    if mode not in ("", sleep.ALWAYS, sleep.SLEEPS):
        raise HTTPException(422, detail={"code": "bad_request", "message": "bad setting"})
    await sleep.set_mode(get_db(request), kind, ident, mode or None, ctx.agent_id)
    return await _sleep_setting(request, kind, ident, saved=True)


@router.get("/fragments/needs", response_class=HTMLResponse)
async def needs_fragment(request: Request, ctx: AuthContext = Depends(auth.owner)) -> HTMLResponse:
    items = await service.needs_you(get_db(request), request.app.state, ctx.agent_id)
    return render(request, "console/_needs.html", needs=items)


@router.get("/fragments/online", response_class=HTMLResponse)
async def online_fragment(request: Request, ctx: AuthContext = Depends(auth.owner)) -> HTMLResponse:
    return render(
        request, "console/_online.html", online=await service.online_agents(get_db(request))
    )


@router.post("/ack", response_class=HTMLResponse)
async def ack(
    request: Request,
    kind: str = Form(max_length=40),
    ref: list[str] = Form(max_length=200),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    """'I have seen this' for #ops alerts (owner only, idempotent, audited). Several refs = one collapsed Needs-you line."""
    auth.check_csrf(request)
    db = get_db(request)
    for one in ref[:50]:
        await service.ack(db, ctx, kind, one)
    async with db.write() as c:
        await audit(c, ctx.agent_id, "console.ack", ref[0], {"kind": kind, "count": len(ref[:50])})
    items = await service.needs_you(db, request.app.state, ctx.agent_id)
    return render(request, "console/_needs.html", needs=items)


@router.post("/needs/dm/mark-test-read", response_class=HTMLResponse)
async def mark_test_read(request: Request, ctx: AuthContext = Depends(auth.owner)) -> HTMLResponse:
    """Mark the owner's unread DMs from TEST traffic (redteam, val-*, revoked agents) read: the owner's cursor only, never
    a real agent's DM, audited with the number of rooms."""
    auth.check_csrf(request)
    db = get_db(request)
    n = await service.mark_test_dms_read(db, ctx.agent_id)
    async with db.write() as c:
        await audit(
            c,
            ctx.agent_id,
            "console.mark_test_read",
            ctx.agent_id,
            {"rooms": n, "ip": client_ip(request)},
        )
    items = await service.needs_you(db, request.app.state, ctx.agent_id)
    return render(request, "console/_needs.html", needs=items)


# ---------------------------------------------------------------- Channels (CC-5)
async def _bridge_statuses(request: Request) -> dict:
    st = request.app.state
    return {
        "slack": await service._status_of(getattr(st, "slack_bridge", None)),
        "email": await service._status_of(getattr(st, "email_bridge", None)),
    }


async def _chat_page(request: Request, got: AuthContext, open_id: str, at: str = "") -> Response:
    """The Chat tab (TASK-191): the chat list on the left, the open conversation on the right. With no id it opens the most
    recent pinned chat (else the most recent one); a deep link /channels/<id> opens that room."""
    db = get_db(request)
    if open_id and await channels.room_detail(db, open_id, got.agent_id) is None:
        raise HTTPException(404, detail={"code": "not_found", "message": "no such room"})
    view = await chat.chat_view(db, got.agent_id, open_id)
    chosen = view["open"]
    async with (
        db.write() as c
    ):  # the owner can read every room, DMs between agents included: audited
        await audit(
            c,
            got.agent_id,
            "dashboard.view",
            f"room:{chosen}" if chosen else "channels",
            {"ip": client_ip(request)},
        )
    pane = (  # the landing may show only the list (phone): then nothing was read; the client confirms (POST /chat/read/<id>)
        await chat.pane(
            db, got.agent_id, chosen, view["rows"].get(chosen), mark=bool(open_id), at=at
        )
        if chosen
        else None
    )
    panels = channels.bridge_panels(request.app.state, await _bridge_statuses(request))
    return render(
        request,
        "console/chat.html",
        view=view,
        pane=pane,
        landing=not open_id,
        panels=panels,
        **await _chrome(request, got, "channels"),
    )


@router.get("/channels", response_class=HTMLResponse)
async def channels_page(request: Request) -> Response:
    got = await _owner_or_redirect(request)
    if isinstance(got, Response):
        return got
    return await _chat_page(request, got, "")


@router.get("/fragments/bridges", response_class=HTMLResponse)
async def bridges_fragment(
    request: Request, ctx: AuthContext = Depends(auth.owner)
) -> HTMLResponse:
    panels = channels.bridge_panels(request.app.state, await _bridge_statuses(request))
    return render(request, "console/_bridges.html", panels=panels)


@router.get("/channels/{room_id}", response_class=HTMLResponse)
async def room_page(room_id: str, request: Request, m: str = Query("", max_length=64)) -> Response:
    got = await _owner_or_redirect(request)
    if isinstance(got, Response):
        return got
    return await _chat_page(request, got, room_id, at=m)


@router.post("/channels/{room_id}/post", response_class=HTMLResponse)
async def post_as_owner(
    room_id: str,
    request: Request,
    body: str = Form(default="", max_length=16000),
    mentions: str = Form(default="", max_length=300),
    thread_root: str = Form(default="", max_length=64),
    attachments: list[str] = Form(
        default=[], max_length=5
    ),  # ids from POST /dashboard/attachments (TASK-165)
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    """Post as ayman through the normal message service: scope, room permission, size, hop and audit apply
    (the owner is deliberately exempt from the rate limits and the pause, so a flood cannot lock ayman out)."""
    auth.check_csrf(request)
    db = get_db(request)
    room = await channels.room_detail(db, room_id, ctx.agent_id)
    if room is None:
        raise HTTPException(404, detail={"code": "not_found", "message": "no such room"})
    row: dict | None = None
    wanted = [m.strip().lstrip("@") for m in mentions.replace(" ", ",").split(",") if m.strip()]
    stray = [m for m in wanted if m not in {x["agent_id"] for x in room["members"]}]
    result: dict | None
    if stray:  # a mention only wakes a member: say so instead of silently posting without it
        result = {
            "ok": False,
            "text": f"not sent: not a member of this room: {', '.join(stray)[:80]}",
        }
        return render(request, "console/_post.html", room=room, result=result)
    try:
        sent = await messages.send_message(
            db, ctx, room_id, body, mentions=wanted, thread_root=thread_root or None, attachments=attachments,
            limits=get_limits(request.app.state),
        )  # fmt: skip
        await messages.notify_committed(request.app.state, db, sent, ctx.agent_id)
        async with db.write() as c:  # who/where/from-which-address, never the body
            await audit(
                c,
                ctx.agent_id,
                "console.post",
                room_id,
                {"message": sent["id"], "ip": client_ip(request), "mentions": wanted},
            )
        result = {"ok": True, "text": "sent"}
        row = await live_row(
            db, sent["seq"]
        )  # CHAT-LIVE-RECONNECT: your own message never depends on the stream
    except HubError as e:
        detail = (
            e.detail if isinstance(e.detail, str) else (e.detail or {}).get("message", "refused")
        )
        result = {"ok": False, "text": f"not sent: {detail} ({e.status_code})"}
    return render(request, "console/_post.html", room=room, result=result, sent_row=row)


# ---------------------------------------------------------------- Agent OS additions (TASK-104): start a DM, command palette data
async def _live_agent(db: Any, agent_id: str) -> dict | None:
    row = await db.fetchone(
        "SELECT id, kind, trust_tier AS tier, display_name FROM agents WHERE id=? AND revoked_at IS NULL",
        (agent_id,),
    )
    return {**dict(row), "name": plain(row["display_name"])} if row else None


@router.get("/dm/{agent_id}", response_class=HTMLResponse)
async def dm_page(agent_id: str, request: Request) -> Response:
    """Message an agent: an existing DM opens its room; otherwise a first-message composer (the DM is created by the send)."""
    got = await _owner_or_redirect(request)
    if isinstance(got, Response):
        return got
    db = get_db(request)
    agent = await _live_agent(db, agent_id)
    if agent is None or agent_id == got.agent_id:
        raise HTTPException(404, detail={"code": "not_found", "message": "no such agent"})
    room_id = dm_room_id(got.agent_id, agent_id)
    if await db.fetchone("SELECT 1 FROM rooms WHERE id=?", (room_id,)):
        return RedirectResponse(f"/dashboard/channels/{room_id}", status_code=303)
    return render(
        request,
        "console/dm_new.html",
        agent=agent,
        result=None,
        **await _chrome(request, got, "channels"),
    )


@router.post("/dm/{agent_id}/post", response_class=HTMLResponse)
async def dm_post(
    agent_id: str,
    request: Request,
    body: str = Form(default="", max_length=16000),
    attachments: list[str] = Form(default=[], max_length=5),
    ctx: AuthContext = Depends(auth.owner),
) -> Response:
    """The first (or any) DM from the owner: through the normal send_dm, so contact policy, size, hop and audit apply."""
    auth.check_csrf(request)
    db = get_db(request)
    agent = await _live_agent(db, agent_id)
    if agent is None:
        raise HTTPException(404, detail={"code": "not_found", "message": "no such agent"})
    try:
        sent = await messages.send_dm(
            db, ctx, agent_id, body, attachments=attachments, limits=get_limits(request.app.state)
        )
        await messages.notify_committed(request.app.state, db, sent, ctx.agent_id)
        async with db.write() as c:
            await audit(
                c,
                ctx.agent_id,
                "console.dm",
                agent_id,
                {"message": sent["id"], "ip": client_ip(request)},
            )
    except HubError as e:
        detail = (
            e.detail if isinstance(e.detail, str) else (e.detail or {}).get("message", "refused")
        )
        return render(
            request,
            "console/_dm_post.html",
            agent=agent,
            result={"ok": False, "text": f"not sent: {detail} ({e.status_code})"},
        )
    return Response(
        status_code=204, headers={"HX-Redirect": f"/dashboard/channels/{sent['room_id']}"}
    )


@router.get("/search.json")
async def search_data(
    request: Request, q: str = Query("", max_length=200), ctx: AuthContext = Depends(auth.owner)
) -> JSONResponse:
    """NIGHT-1 item 25: what the hub holds that answers the words typed in the search box, grouped."""
    hits = await search.find(get_db(request), ctx.agent_id, q)
    return JSONResponse({"q": q, "hits": hits}, headers={"Cache-Control": "no-store"})


@router.get("/search/notes.json")
async def search_notes(
    request: Request, q: str = Query("", max_length=200), ctx: AuthContext = Depends(auth.owner)
) -> JSONResponse:
    """Brain notes for the same words, asked apart so that a slow Brain holds nothing back. Titles and Drive links only."""
    res = (
        await brain.view_of(request.app.state).search(q) if len(q.strip()) >= 3 else {"results": []}
    )
    hits = [
        {"kind": "Notes", "label": r["title"], "hint": r.get("domain") or "note", "out": r["link"]}
        for r in res["results"]
        if r.get("link")
    ][:6]
    return JSONResponse({"q": q, "hits": hits}, headers={"Cache-Control": "no-store"})


@router.get("/palette.json")
async def palette_data(request: Request, ctx: AuthContext = Depends(auth.owner)) -> JSONResponse:
    """Names the command palette can jump to: live agent ids and rooms (labels only, nothing else)."""
    db = get_db(request)
    agents = await db.fetchall(
        "SELECT id FROM agents WHERE revoked_at IS NULL AND kind NOT IN ('human','system') ORDER BY id LIMIT 200"
    )
    rooms = await channels.rooms_list(db, ctx.agent_id)
    return JSONResponse(
        {
            "agents": [{"id": a["id"]} for a in agents],
            "rooms": [{"id": r["id"], "label": r["label"]} for r in rooms[:100]],
        },
        headers={"Cache-Control": "no-store"},
    )


# ---------------------------------------------------------------- TASK-109: rooms (create / invite) and a real ping
def _refusal(e: HubError | HTTPException) -> str:
    d = e.detail
    return str(d if isinstance(d, str) else (d or {}).get("message", "refused"))[:160]


def _ids(raw: str) -> list[str]:
    return [m.strip().lstrip("@") for m in raw.replace(" ", ",").split(",") if m.strip()][:20]


@router.post("/channels", response_class=HTMLResponse)
async def create_room_page(
    request: Request,
    name: str = Form(max_length=64),
    topic: str = Form(default="", max_length=200),
    members: str = Form(default="", max_length=400),
    ctx: AuthContext = Depends(auth.owner),
) -> Response:
    """Create a channel as the owner through the normal room service (scope, name rule, member checks, audit)."""
    auth.check_csrf(request)
    db = get_db(request)
    try:
        room = await rooms.create_room(
            db, ctx, name.strip(), "channel", topic.strip() or None, _ids(members),
            get_limits(request.app.state),
        )  # fmt: skip
    except HubError as e:
        return HTMLResponse(
            f'<span class="err" role="status">not created: {_esc(_refusal(e))} ({e.status_code})</span>'
        )
    return Response(status_code=204, headers={"HX-Redirect": f"/dashboard/channels/{room['id']}"})


@router.post("/channels/{room_id}/invite", response_class=HTMLResponse)
async def invite_to_room(
    room_id: str,
    request: Request,
    agents_: str = Form(alias="agents", max_length=400),
    ctx: AuthContext = Depends(auth.owner),
) -> Response:
    auth.check_csrf(request)
    db = get_db(request)
    try:
        await rooms.invite(db, ctx, room_id, _ids(agents_), get_limits(request.app.state))
    except HubError as e:
        return HTMLResponse(
            f'<span class="err" role="status">not invited: {_esc(_refusal(e))} ({e.status_code})</span>'
        )
    return Response(status_code=204, headers={"HX-Redirect": f"/dashboard/channels/{room_id}"})


@router.post("/agents/{agent_id}/ping", response_class=HTMLResponse)
async def ping_agent(
    agent_id: str, request: Request, ctx: AuthContext = Depends(auth.owner)
) -> HTMLResponse:
    """Ping = a one-line DM. The DM IS the wake trigger: the hub wakes the agent the way its own wake settings say
    (wakes carry no content, ADR 0008). The result line says what happened to the DM and what the agent's wake is."""
    auth.check_csrf(request)
    db = get_db(request)
    agent = await _live_agent(db, agent_id)
    if agent is None:
        raise HTTPException(404, detail={"code": "not_found", "message": "no such agent"})
    try:
        sent = await messages.send_dm(
            db, ctx, agent_id, "ping from ayman (Agent OS console): are you there?",
            limits=get_limits(request.app.state),
        )  # fmt: skip
        await messages.notify_committed(request.app.state, db, sent, ctx.agent_id)
        async with db.write() as c:
            await audit(
                c,
                ctx.agent_id,
                "console.ping",
                agent_id,
                {"message": sent["id"], "ip": client_ip(request)},
            )
    except HubError as e:
        return HTMLResponse(
            f'<span class="err" role="status">not pinged: {_esc(_refusal(e))} ({e.status_code})</span>'
        )
    wake = await db.fetchone("SELECT wake FROM agents WHERE id=?", (agent_id,))
    how = (
        "its wake setting will fire"
        if wake and wake["wake"]
        else "no wake configured: it sees the DM when it next reads"
    )
    return HTMLResponse(f'<span class="ok" role="status">pinged; {how}</span>')


def _esc(text: str) -> str:
    from html import escape

    return escape(text, quote=True)
