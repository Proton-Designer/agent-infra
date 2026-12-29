"""Owner-only dashboard: Jinja pages, HTMX fragments, an SSE live feed, and the pause button.

Read-only except pause/resume and assigning a submitted task to an idle agent (owner actions,
CSRF-protected the same way). Message content is untrusted peer data: Jinja autoescapes it and
the feed script writes it with textContent. Never mount this on the public endpoint.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections import defaultdict
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sse_starlette.sse import EventSourceResponse

from hub.agents import service as agents
from hub.auth.audit import audit
from hub.auth.deps import AuthContext, authenticate_token, get_db
from hub.auth.limiter import client_ip
from hub.console import timefmt
from hub.console.text import reveal
from hub.dashboard import auth
from hub.dashboard.assets import asset
from hub.db.conn import Database
from hub.db.util import now
from hub.delivery import receipts
from hub.delivery.stream import RECHECK_S, _still_valid
from hub.limits import Limits, get_limits
from hub.messages import reactions
from hub.messages import service as messages
from hub.messages.envelope import ENVELOPE_SELECT
from hub.oauth import families as oauth_families
from hub.oauth import identity as oauth_identity
from hub.oauth import service as oauth
from hub.oauth import slots as cloud_slots
from hub.rooms import service as rooms
from hub.rooms.errors import HubError
from hub.teams import cardtruth

HERE = Path(__file__).parent
templates = Jinja2Templates(directory=str(HERE / "templates"))  # autoescape on for .html
templates.env.filters.update(
    {"t12": timefmt.t12, "d12": timefmt.d12, "w12": timefmt.w12, "ctime": timefmt.ctime}
)  # TASK-172: 12-hour times, CONSOLE-TIME-CT: in one zone
templates.env.globals["console_tz"] = timefmt.zone_name
templates.env.globals["asset"] = asset
router = APIRouter(prefix="/dashboard", tags=["dashboard"], include_in_schema=False)

RECENT = 30
TASK_STATES = ("submitted", "working", "input_required", "completed", "failed", "canceled")
DONE_STATES = ("completed", "failed", "canceled")
BOARD_ACTIVE_LIMIT = 100
BOARD_DONE_LIMIT = 15
TITLE_MAX = 120
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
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
        "room_id": env_row["room_id"],
        "from": env_row["sender_id"],
        "kind": env_row["kind"],
        "thread_root": env_row["thread_root"],
        "sent_at": env_row["created_at"],
        # Full body (bodies are capped at 16 KB on write). The page collapses long ones behind "show all"; cutting here made
        # the rest unrecoverable in the live feed.
        "content": reveal(body),
    }


async def agents_by_machine(db: Database) -> list[tuple[str, list[dict[str, Any]]]]:
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for a in await agents.list_agents(db):
        groups[a["machine"] or "(no machine)"].append(a)
    return sorted(groups.items())


def _task_title(body: str, data_json: str | None) -> str:
    """Untrusted peer text, shown autoescaped and truncated: the task title, else the first line."""
    title = ""
    try:
        d = json.loads(data_json) if data_json else None
        t = d.get("task", {}).get("title") if isinstance(d, dict) else None
        title = t if isinstance(t, str) else ""
    except ValueError:
        pass
    title = title or (body.strip().splitlines() or [""])[0]
    return title if len(title) <= TITLE_MAX else title[: TITLE_MAX - 1] + "…"


async def task_board(db: Database) -> dict[str, Any]:
    """Tasks by A2A state (+ the idle agents a submitted task can be dragged onto)."""
    cols: dict[str, list[dict[str, Any]]] = {st: [] for st in TASK_STATES}
    for st in TASK_STATES:
        limit = BOARD_DONE_LIMIT if st in DONE_STATES else BOARD_ACTIVE_LIMIT
        rows = await db.fetchall(
            "SELECT t.message_id, t.state, t.assignee_id, t.updated_at, t.result_ref, m.sender_id,"
            " m.body, m.data, m.created_at, r.id AS room_id, r.name AS room_name, a.machine AS machine"
            " FROM tasks t JOIN messages m ON m.id = t.message_id JOIN rooms r ON r.id = m.room_id"
            " LEFT JOIN agents a ON a.id = t.assignee_id WHERE t.state = ? AND t.updated_at >= ?"
            " ORDER BY t.updated_at DESC LIMIT ?",
            (st, cardtruth.done_cut() if st in DONE_STATES else "", limit),
        )
        for r in rows:
            cols[st].append(
                {
                    "id": r["message_id"],
                    "title": _task_title(r["body"], r["data"]),
                    "from": r["sender_id"],
                    "room": r["room_name"] or r["room_id"],
                    "assignee": r["assignee_id"],
                    "machine": r["machine"],
                    "updated_at": r["updated_at"],
                    "result_ref": r["result_ref"],
                }
            )
    idle = [
        a
        for a in await agents.list_agents(db)
        if a["presence"]["status"] == "idle" and a["id"] != "ayman"
    ]
    return {"columns": [(st, cols[st]) for st in TASK_STATES], "idle": idle}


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
    return await reactions.attach(db, [_short(r) for r in rows])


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


@router.get("/classic", response_class=HTMLResponse)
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
        board=await task_board(db),
        rooms=await rooms_summary(db),
        messages=list(reversed(await recent_messages(db))),
        paused=await _paused(request),
        now=now(),
        oauth_enabled=request.app.state.settings.public_oauth_enabled,
        oauth=await _oauth_view(db, allow=request.app.state.settings.oauth_auto_approve),
    )


@router.get("/fragments/agents", response_class=HTMLResponse)
async def agents_fragment(request: Request, ctx: AuthContext = Depends(auth.owner)) -> HTMLResponse:
    return render(request, "_agents.html", groups=await agents_by_machine(get_db(request)))


@router.get("/fragments/board", response_class=HTMLResponse)
async def board_fragment(request: Request, ctx: AuthContext = Depends(auth.owner)) -> HTMLResponse:
    return render(request, "_board.html", board=await task_board(get_db(request)))


async def do_assign(request: Request, ctx: AuthContext, message_id: str, agent_id: str) -> None:
    """Owner action: DM + mention an idle agent about a submitted task. The DM carries NO task text
    (the title is peer content; it must not be re-sent under the owner's name): a fixed sentence
    and the task id; the agent reads the task itself and claims it (atomic, so a race is safe)."""
    db = get_db(request)
    task = await db.fetchone(
        "SELECT t.state, m.room_id FROM tasks t JOIN messages m ON m.id = t.message_id"
        " WHERE t.message_id = ?",
        (message_id,),
    )
    if task is None:
        raise HTTPException(404, detail={"code": "not_found", "message": "no such task"})
    if task["state"] != "submitted":
        raise HTTPException(409, detail={"code": "conflict", "message": "task is not submitted"})
    target = next((a for a in await agents.list_agents(db) if a["id"] == agent_id), None)
    if target is None or target["id"] == ctx.agent_id:
        raise HTTPException(404, detail={"code": "not_found", "message": "no such agent"})
    if target["presence"]["status"] != "idle":
        raise HTTPException(409, detail={"code": "conflict", "message": "agent is not idle"})
    if await rooms.get_member(db, task["room_id"], agent_id) is None:
        raise HTTPException(
            422, detail={"code": "invalid", "message": "agent is not in the task's room"}
        )
    try:
        sent = await messages.send_dm(
            db,
            ctx,
            agent_id,
            f"Task {message_id} was assigned to you from the dashboard. Read it and claim it "
            "with claim_task if you can do it.",
            data={"assigned_task": message_id},
            mentions=[agent_id],
            limits=get_limits(request.app.state),
        )
    except HubError as e:
        raise HTTPException(
            e.status_code, detail={"code": "denied", "message": "assignment refused by the hub"}
        ) from None
    await messages.notify_committed(request.app.state, db, sent, ctx.agent_id)
    async with db.write() as c:
        await audit(c, ctx.agent_id, "dashboard.assign", message_id, {"agent": agent_id})


@router.post("/tasks/{message_id}/assign", response_class=HTMLResponse)
async def assign_task(
    message_id: str,
    request: Request,
    agent_id: str = Form(max_length=64),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    auth.check_csrf(request)
    await do_assign(request, ctx, message_id, agent_id)
    return render(request, "_board.html", board=await task_board(get_db(request)))


@router.get("/fragments/rooms", response_class=HTMLResponse)
async def rooms_fragment(request: Request, ctx: AuthContext = Depends(auth.owner)) -> HTMLResponse:
    return render(request, "_rooms.html", rooms=await rooms_summary(get_db(request)))


async def _set_pause(request: Request, ctx: AuthContext, paused: bool) -> HTMLResponse:
    auth.check_csrf(request)
    await Limits.set_paused(get_db(request), ctx.agent_id, paused)  # audits admin.pause/resume
    if request.headers.get("hx-target") == "pause-tile":  # the Security page's big switch
        return render(request, "console/_sec_pause.html", paused=await _paused(request))
    return render(request, "_pause.html", paused=await _paused(request))


@router.post("/pause", response_class=HTMLResponse)
async def pause(request: Request, ctx: AuthContext = Depends(auth.owner)) -> HTMLResponse:
    return await _set_pause(request, ctx, True)


@router.post("/resume", response_class=HTMLResponse)
async def resume(request: Request, ctx: AuthContext = Depends(auth.owner)) -> HTMLResponse:
    return await _set_pause(request, ctx, False)


RECEIPT_TICK_S = 3  # how often the dashboard stream checks whether a receipt changed


@router.get("/receipts")
async def receipts_json(
    request: Request,
    room: str = Query(min_length=1, max_length=64),
    ctx: AuthContext = Depends(auth.owner),
) -> JSONResponse:
    """TASK-183: receipts for the owner's own messages in one room (owner session only; ids, seqs and times, never content)."""
    db = get_db(request)
    got = await receipts.for_room(
        db, room, ctx.agent_id, queued=True
    )  # TASK-213: say "queued" when they are mid-turn
    return JSONResponse(got, headers=SECURITY_HEADERS)


async def live_row(db: Database, seq: int) -> dict[str, Any] | None:
    """One message as the live feed draws it: what the stream sends, and what the answer to the owner's own post carries."""
    row = await db.fetchone(ENVELOPE_SELECT + " WHERE m.seq = ?", (seq,))
    if row is None:
        return None
    short = _short(row)
    short["reactions"] = []
    if short.get(
        "thread_root"
    ):  # a live reply quotes what it answers (TASK-114), same as a page load
        root = await db.fetchone(ENVELOPE_SELECT + " WHERE m.id = ?", (short["thread_root"],))
        if root is not None:
            rs = _short(root)
            short["reply_to"] = {"from": rs["from"], "snippet": rs["content"][:90]}
    return short


@router.get("/stream")
async def stream(request: Request, ctx: AuthContext = Depends(auth.owner)) -> EventSourceResponse:
    """Live feed: every committed message in every room, as JSON (rendered with textContent)."""
    db = get_db(request)
    notifier = request.app.state.notifier
    async with db.write() as c:
        await audit(c, ctx.agent_id, "dashboard.stream", None, {"ip": client_ip(request)})
    tap, rtap = notifier.tap(), notifier.tap_reactions()

    async def events() -> AsyncIterator[dict[str, str]]:
        getters: dict[str, asyncio.Task[Any]] = {}
        last_fp: tuple[Any, ...] = await receipts.fingerprint(db)
        last_check = time.monotonic()
        try:
            yield {"event": "hello", "data": json.dumps({"server_time": now()})}
            while True:
                if tap.overflowed and tap.queue.empty():
                    yield {"event": "lagging", "data": "{}"}  # events were dropped: reload
                    return
                for name, q in (("m", tap.queue), ("r", rtap.queue)):
                    if name not in getters:
                        getters[name] = asyncio.ensure_future(q.get())
                done, _ = await asyncio.wait(
                    getters.values(), timeout=RECEIPT_TICK_S, return_when=asyncio.FIRST_COMPLETED
                )
                # TASK-183: a receipt may have changed (a cursor moved, a delivery or wake, activity, a post): ids only, no content
                fp = await receipts.fingerprint(db)
                if fp != last_fp:
                    last_fp = fp
                    yield {"event": "receipt", "data": "{}"}
                # The cookie token may have been revoked since the stream opened.
                if time.monotonic() - last_check >= RECHECK_S or done:
                    last_check = time.monotonic()
                    if not await _still_valid(db, ctx.token_id, ctx.agent_id):
                        return
                for name in [n for n, t in getters.items() if t in done]:
                    _type, data = getters.pop(name).result()
                    if (
                        name == "r"
                    ):  # TASK-142: a reaction changed: the chips of that one message, nothing else
                        yield {
                            "event": "reaction",
                            "data": json.dumps(
                                {
                                    k: data[k]
                                    for k in (
                                        "message_id",
                                        "room_id",
                                        "reactions",
                                        "emoji",
                                        "added",
                                        "by",
                                    )
                                }
                            ),
                        }
                        continue
                    if (short := await live_row(db, data["seq"])) is not None:
                        yield {"event": "message", "data": json.dumps(short)}
        finally:
            for t in getters.values():
                t.cancel()
            notifier.untap(tap)
            notifier.untap_reactions(rtap)

    return EventSourceResponse(events(), ping=15, headers=SECURITY_HEADERS)


# ---------------------------------------------------------------- OAuth connections (TASK-023)
def _public_origin(request: Request) -> str:
    """The https origin the connectors use (HUB_PUBLIC_BASE_URL), '' when the public endpoint is not configured."""
    from hub.public.app import PublicConfigError, public_origin

    try:
        return public_origin(request.app.state.settings)
    except PublicConfigError:
        return ""


def oauth_signature(
    pending: list[dict[str, Any]],
    connections: list[dict[str, Any]],
    slots_: list[dict[str, Any]] | None = None,
) -> str:
    """What the owner SEES in the panel, as a short hash: the pending requests (id, changed) and the connections (agent,
    active, scopes). Not the sign-ins (their times move with every token refresh). The 5 s poll sends the signature it
    last rendered; an unchanged panel is answered 204 and NOT swapped, so ticked boxes and typed domains survive (TASK-095)."""
    basis = json.dumps(
        [
            [(p["id"], bool(p["changed"])) for p in pending],
            [(c["agent_id"], bool(c["active"]), c["scopes"]) for c in connections],
            [
                (
                    x["slug"],
                    x["agent_id"],
                    x["active"],
                    x["legacy_grants"],
                    x.get("state"),
                    x.get("other"),
                    x.get("old_works"),
                )
                for x in slots_ or []
            ],
        ],
        sort_keys=True,
    )
    return hashlib.sha256(basis.encode()).hexdigest()[:16]


async def _oauth_view(
    db: Database,
    error: str | None = None,
    allow: list[str] | tuple[str, ...] = (),
    origin: str = "",
    known_sig: str | None = None,
) -> dict[str, Any]:
    """`known_sig`: what the caller already shows. When it still holds, the costly part (the last tool calls) is left out."""
    pending, connections = await oauth.pending(db), await oauth.connections(db)
    slots_list = await cloud_slots.listing(db, origin) if origin else []
    shared = await oauth_identity.multiply_bound(db)  # TASK-222
    for c in connections:  # TASK-095: a revoked allow-listed app is re-approved on its next connect: the panel says how to block it
        c["auto_listed"] = oauth.auto_kind(c["client_id"], allow) is not None
    sig = oauth_signature(pending, connections, slots_list)
    if connections and sig != known_sig:
        called = await oauth_families.last_calls(db)
        for c in connections:
            c["last_call"] = called.get(c["agent_id"])
    return {
        "pending": pending,
        "connections": connections,
        "kinds": oauth.CLIENT_KINDS,
        "slots": slots_list,
        "moving": {x["agent_id"] for x in slots_list if x["moving"]},
        "shared": shared,
        "slot_kinds": cloud_slots.KINDS,
        "error": error,
        "sig": sig,
    }


async def _oauth_panel(request: Request, error: str | None = None) -> HTMLResponse:
    allow = request.app.state.settings.oauth_auto_approve
    return render(
        request,
        "_oauth.html",
        oauth=await _oauth_view(get_db(request), error, allow, _public_origin(request)),
    )


@router.get("/fragments/oauth", response_class=HTMLResponse)
async def oauth_fragment(
    request: Request, sig: str | None = None, ctx: AuthContext = Depends(auth.owner)
) -> Response:
    view = await _oauth_view(
        get_db(request),
        allow=request.app.state.settings.oauth_auto_approve,
        origin=_public_origin(request),
        known_sig=sig,
    )
    if sig and sig == view["sig"]:
        return Response(
            status_code=204
        )  # htmx does not swap a 204: the form being filled in stays as it is
    return render(request, "_oauth.html", oauth=view)


@router.post("/oauth/{request_id}/approve", response_class=HTMLResponse)
async def oauth_approve(
    request_id: str,
    request: Request,
    scope: list[str] = Form(default=[]),
    domains: str = Form(default="", max_length=300),
    kind: str = Form(default="claude_app", max_length=20),
    confirm_changed: str = Form(default="", max_length=5),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    auth.check_csrf(request)
    wanted = list(scope) + [
        f"brain:read:{d.strip().lower()}" for d in domains.split(",") if d.strip()
    ]
    try:
        await oauth.approve(
            get_db(request), ctx.agent_id, request_id, wanted, kind, confirm_changed == "yes"
        )
        await oauth_identity.enforce(
            get_db(request), request.app.state.settings.oauth_split_shared
        )  # TASK-222
    except oauth.OAuthError as e:
        return await _oauth_panel(request, f"{e.error}: {e.description}")
    return await _oauth_panel(request)


@router.post("/oauth/{request_id}/deny", response_class=HTMLResponse)
async def oauth_deny(
    request_id: str, request: Request, ctx: AuthContext = Depends(auth.owner)
) -> HTMLResponse:
    auth.check_csrf(request)
    await oauth.deny(get_db(request), ctx.agent_id, request_id)
    return await _oauth_panel(request)


@router.post("/oauth/connections/{agent_id}/revoke", response_class=HTMLResponse)
async def oauth_revoke(
    agent_id: str, request: Request, ctx: AuthContext = Depends(auth.owner)
) -> HTMLResponse:
    auth.check_csrf(request)
    try:
        await oauth.revoke_connection(get_db(request), ctx.agent_id, agent_id)
    except oauth.OAuthError as e:
        return await _oauth_panel(request, f"{e.error}: {e.description}")
    return await _oauth_panel(request)


@router.post("/oauth/slots", response_class=HTMLResponse)
async def oauth_slot_add(
    request: Request,
    name: str = Form(default="", max_length=80),
    kind: str = Form(default="claude_app", max_length=20),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    """TASK-139: the owner adds a cloud agent: it gets its own connector address (/a/<slug>/mcp) and, on its first sign-in, its own identity."""
    auth.check_csrf(request)
    try:
        await cloud_slots.create(get_db(request), ctx.agent_id, name, kind)
    except cloud_slots.SlotError as e:
        return await _oauth_panel(request, str(e))
    return await _oauth_panel(request)


@router.post("/oauth/slots/{slug}/finish-move", response_class=HTMLResponse)
async def oauth_slot_finish_move(
    slug: str, request: Request, ctx: AuthContext = Depends(auth.owner)
) -> HTMLResponse:
    auth.check_csrf(request)
    try:
        await cloud_slots.finish_move(
            get_db(request), ctx.agent_id, slug, request.app.state.notifier
        )
    except cloud_slots.SlotError as e:
        return await _oauth_panel(request, str(e))
    return await _oauth_panel(request)


@router.post("/oauth/slots/{slug}/close", response_class=HTMLResponse)
async def oauth_slot_close(
    slug: str, request: Request, ctx: AuthContext = Depends(auth.owner)
) -> HTMLResponse:
    """The way back from a move that is not finished: the new address goes, the old connection stays as it is."""
    auth.check_csrf(request)
    try:
        await cloud_slots.close(get_db(request), ctx.agent_id, slug, request.app.state.notifier)
    except cloud_slots.SlotError as e:
        return await _oauth_panel(request, str(e))
    return await _oauth_panel(request)


@router.post("/messages/{message_id}/react")
async def console_react(
    message_id: str,
    request: Request,
    emoji: str = Form(max_length=16),
    ctx: AuthContext = Depends(auth.owner),
) -> JSONResponse:
    """TASK-142: Ayman reacts from the console (toggle). The reaction is HIS (identity from the console session)."""
    auth.check_csrf(request)
    db = get_db(request)
    res = await reactions.toggle(db, ctx, message_id, emoji, limits=get_limits(request.app.state))
    await reactions.publish(request.app.state, db, res, ctx.kind)
    return JSONResponse({k: res[k] for k in ("message_id", "emoji", "added", "reactions")})
