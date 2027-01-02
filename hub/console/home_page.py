"""The Home page (TASK-171, option C): briefing + command bar + cards, live. The data comes from hub.console.home (eng2's server half);
this module renders it (HTML fragments the page refreshes over the existing SSE) and sends the command-bar message."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from hub.auth.audit import audit
from hub.auth.deps import AuthContext, get_db
from hub.auth.limiter import client_ip
from hub.console import home, needs_card, service
from hub.console.compress import Compressed
from hub.console.home_cmd import DEFAULT_TARGET, CommandError, parse_command
from hub.console.text import unmarked
from hub.dashboard import auth
from hub.dashboard.router import _owner_or_redirect, render
from hub.limits import get_limits
from hub.messages import service as messages
from hub.rooms.errors import HubError
from hub.teams import ask_owner
from hub.teams import service as teams

router = APIRouter(
    prefix="/dashboard", tags=["console"], include_in_schema=False, route_class=Compressed
)
REPLY_MAX = 700
REPLY_WINDOW_H = 12


async def _mentionable(db: Any) -> list[dict[str, Any]]:
    from hub.agents.alias import aliases_of

    names = await aliases_of(db)
    rows = await db.fetchall(
        "SELECT id FROM agents WHERE revoked_at IS NULL AND kind NOT IN ('system','human') AND id != 'ayman' ORDER BY id LIMIT 200"
    )
    return [{"id": r["id"], "names": [r["id"], *names.get(r["id"], [])]} for r in rows]


async def latest_reply(db: Any, owner_id: str) -> dict[str, Any] | None:
    """The newest reply to the owner's most recent command: the last message a peer wrote in the DM room where the owner last spoke
    (within REPLY_WINDOW_H hours). None when there is no recent command or no reply yet."""
    cut = home_since(REPLY_WINDOW_H)
    cmd = await db.fetchone(
        "SELECT m.room_id, m.seq, m.created_at FROM messages m JOIN rooms r ON r.id=m.room_id AND r.kind='dm'"
        # a task given or taken back is one of Ayman's messages too, but nobody owes an answer to it here
        " WHERE m.sender_id=? AND m.created_at > ? AND m.kind='text' AND COALESCE(json_extract(m.data, '$.kind'), '')=''"
        " ORDER BY m.seq DESC LIMIT 1",
        (owner_id, cut),
    )
    if cmd is None:
        return None
    row = await db.fetchone(
        "SELECT m.sender_id, m.body, m.created_at FROM messages m WHERE m.room_id=? AND m.seq > ? AND m.sender_id != ?"
        " ORDER BY m.seq DESC LIMIT 1",
        (cmd["room_id"], cmd["seq"], owner_id),
    )
    peer = await db.fetchone(
        "SELECT agent_id FROM members WHERE room_id=? AND agent_id != ? LIMIT 1",
        (cmd["room_id"], owner_id),
    )
    who = row["sender_id"] if row else (peer["agent_id"] if peer else None)
    info = await home._agent_info(db) if who else {}
    return {
        "room": cmd["room_id"],
        "name": home.friendly_name(who, info.get(who)) if who else None,
        "href": f"/dashboard/channels/{cmd['room_id']}",
        "from": row["sender_id"] if row else (peer["agent_id"] if peer else None),
        "text": service.trunc(unmarked(row["body"] or ""), REPLY_MAX) if row else None,
        "ago": service.ago(row["created_at"]) if row else None,
        "asked_ago": service.ago(cmd["created_at"]),
    }


def home_since(hours: int) -> str:
    from datetime import UTC, datetime, timedelta

    return (
        (datetime.now(UTC) - timedelta(hours=hours))
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


@router.get("/fragments/home", response_class=HTMLResponse)
async def home_fragment(
    request: Request, hidden: int = 0, ctx: AuthContext = Depends(auth.owner)
) -> HTMLResponse:
    return await _home_cards(request, ctx, hidden=bool(hidden))


async def home_data(request: Request, ctx: AuthContext, *, hidden: bool = False) -> dict[str, Any]:
    """What the Home page and its refresh fragment both draw."""
    data = await home.build(get_db(request), request.app.state, ctx, include_hidden=hidden)
    key = request.cookies.get(auth.COOKIE, "")
    card = data["needs"]["card"]
    for row in [*card["rows"], *card["notices"], *card["system_items"]]:
        row["stamp"] = needs_card.stamp(
            key, row["seen"]
        )  # what this page showed him; his buttons send it back
    return data


async def _home_cards(
    request: Request, ctx: AuthContext, *, hidden: bool = False, sent: str = "", error: str = "", status: int = 200,
    notes_open: bool = False,
) -> HTMLResponse:  # fmt: skip
    data = await home_data(request, ctx, hidden=hidden)
    page = render(
        request, "console/_home.html", h=data, show_hidden=hidden, sent=sent, error=error, notes_open=notes_open
    )  # fmt: skip
    page.status_code = status
    return page


@router.get("/fragments/digest", response_class=HTMLResponse)
async def digest_fragment(request: Request, ctx: AuthContext = Depends(auth.owner)) -> HTMLResponse:
    from hub.delivery import digest

    data = await digest.build(get_db(request))
    return render(request, "console/_digest.html", text=data["text"])


@router.get("/fragments/home/reply", response_class=HTMLResponse)
async def reply_fragment(request: Request, ctx: AuthContext = Depends(auth.owner)) -> HTMLResponse:
    return render(
        request,
        "console/_home_reply.html",
        reply=await latest_reply(get_db(request), ctx.agent_id),
        error=None,
    )


@router.get("/fragments/askbar", response_class=HTMLResponse)
async def askbar_fragment(request: Request, ctx: AuthContext = Depends(auth.owner)) -> HTMLResponse:
    """The top bar's ask bar for the pages that are not Home: the same template as Home's."""
    return render(
        request, "console/home/_askbar.html", mentionable=await _mentionable(get_db(request))
    )


@router.post("/home/command", response_class=HTMLResponse)
async def command(
    request: Request,
    body: str = Form(default="", max_length=16000),
    attachments: list[str] = Form(default=[], max_length=5),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    """The command bar: `@agent text` -> that agent, anything else -> jarvis-orch. A DM from the owner through the normal send path
    (contact policy, size, pause, audit and the wake all apply)."""
    auth.check_csrf(request)
    db = get_db(request)
    error = None
    try:
        target, text = parse_command(body)
        from hub.agents import alias

        real = await alias.resolve(db, target)
        agent = await db.fetchone(
            "SELECT id FROM agents WHERE id=? AND revoked_at IS NULL AND kind NOT IN ('system')",
            (real,),
        )
        if agent is None or real == ctx.agent_id:
            raise CommandError(
                f"No agent called @{target}."
                if target != DEFAULT_TARGET
                else "Jarvis's orchestrator is not available on this hub."
            )
        sent = await messages.send_dm(
            db, ctx, real, text, attachments=attachments, limits=get_limits(request.app.state)
        )
        await messages.notify_committed(request.app.state, db, sent, ctx.agent_id)
        async with db.write() as c:
            await audit(
                c,
                ctx.agent_id,
                "console.dm",
                real,
                {"message": sent["id"], "ip": client_ip(request), "via": "home"},
            )
    except CommandError as e:
        error = str(e)
    except HubError as e:
        detail = (
            e.detail if isinstance(e.detail, str) else (e.detail or {}).get("message", "refused")
        )
        error = f"Not sent: {detail} ({e.status_code})"
    return render(
        request,
        "console/_home_reply.html",
        reply=await latest_reply(db, ctx.agent_id),
        error=error,
        sent=error is None,
    )


@router.post("/home/snooze", response_class=HTMLResponse)
async def snooze(
    request: Request,
    key: str = Form(max_length=200),
    until: str = Form(max_length=20),
    seen: str = Form("", max_length=64),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    auth.check_csrf(request)
    try:  # putting a card away is bound to what he saw of it too
        await _shown(request, ctx, key, seen)
    except HubError:
        return await _home_cards(request, ctx, error=f"Not done: {needs_card.CHANGED}", status=409)
    try:
        await home.snooze(get_db(request), ctx, key, until)
    except HubError as e:
        raise HTTPException(e.status_code, detail=e.detail) from None
    return await home_fragment(request, 0, ctx)


@router.post("/home/answer", response_class=HTMLResponse)
async def answer_ask(
    request: Request,
    ask_id: str = Form(max_length=40),
    choice: int = Form(ge=0, le=4),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    """TASK-241: Ayman's one tap on an agent's question. Owner session and CSRF; nothing else records an answer as his."""
    auth.check_csrf(request)
    try:
        await ask_owner.answer(get_db(request), request.app.state, ctx, ask_id, choice)
    except HubError as e:
        if (
            e.status_code != 409
        ):  # answered or defaulted meanwhile: the fresh page says so by not showing it
            raise HTTPException(e.status_code, detail=e.detail) from None
    return await home_fragment(request, 0, ctx)


async def _shown(request: Request, ctx: AuthContext, item: str, seen: str) -> dict[str, Any]:
    cookie = request.cookies.get(auth.COOKIE, "")
    return await needs_card.shown_item(
        get_db(request), request.app.state, ctx.agent_id, item, cookie, seen, datetime.now(UTC)
    )


@router.post("/home/done", response_class=HTMLResponse)
async def done(
    request: Request,
    key: str = Form(max_length=200),
    seen: str = Form("", max_length=64),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    auth.check_csrf(request)
    notes = key.startswith("ops:")  # the notices list stays open for the next one
    try:
        shown = await _shown(request, ctx, key, seen)
    except HubError:
        return await _home_cards(
            request, ctx, error=f"Not done: {needs_card.CHANGED}", status=409, notes_open=notes
        )
    try:
        await home.done(get_db(request), ctx, key, shown=shown)
    except HubError as e:
        raise HTTPException(e.status_code, detail=e.detail) from None
    return await _home_cards(request, ctx, notes_open=notes)


@router.post("/home/dismiss-all", response_class=HTMLResponse)
async def dismiss_all(
    request: Request,
    item: list[str] = Form(default=[], max_length=200),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    """ "Dismiss all" of one section: exactly the items that section showed (`key|stamp` each); one that changed meanwhile stays."""
    auth.check_csrf(request)
    db = get_db(request)
    pairs = [(k, s) for k, _, s in (x[:300].partition("|") for x in item)]
    found = await needs_card.shown_items(
        db, request.app.state, ctx.agent_id, request.cookies.get(auth.COOKIE, ""), pairs, datetime.now(UTC)
    )  # fmt: skip
    try:
        for row in found:
            await home.done(db, ctx, row["key"], shown=row)
    except HubError as e:
        raise HTTPException(e.status_code, detail=e.detail) from None
    left = len(pairs) - len(found)
    error = f"{left} changed since you saw them and stayed: read them again" if left else ""
    return await _home_cards(request, ctx, error=error, status=409 if left else 200)


@router.post("/home/needs/act", response_class=HTMLResponse)
async def needs_act(request: Request, ctx: AuthContext = Depends(auth.owner)) -> HTMLResponse:
    """A button on a Needs-you task row. Owner session and CSRF; who acts comes from the session, never from the form. A refusal
    is shown on the card, never as an error page: 409 with the card re-rendered when what he saw has changed, else 200."""
    auth.check_csrf(request)
    form = {k: str(v)[:4000] for k, v in (await request.form()).items()}
    try:
        sent = await needs_card.act(
            get_db(request), request.app.state, ctx, form.get("task_id", "")[:40], form.get("action", "")[:12], form,
            datetime.now(UTC), request.cookies.get(auth.COOKIE, ""),
        )  # fmt: skip
    except (HubError, HTTPException) as e:
        detail = (
            e.detail if isinstance(e.detail, str) else (e.detail or {}).get("message", "refused")
        )
        status = 409 if detail == needs_card.CHANGED else 200
        return await _home_cards(request, ctx, error=f"Not done: {detail}", status=status)
    return await _home_cards(request, ctx, sent=sent)


@router.get("/activity", response_class=HTMLResponse)
async def activity_page(request: Request) -> Response:
    """The log: the live feed, #ops and who is online. "All activity" on Home links here."""
    got = await _owner_or_redirect(request)
    if isinstance(got, Response):
        return got
    db = get_db(request)
    view = await service.overview(db, request.app.state, got)
    from hub.console.router import _chrome

    week = (datetime.now(UTC) - timedelta(days=7)).isoformat(timespec="milliseconds")
    return render(
        request,
        "console/activity.html",
        view=view,
        added=await teams.added_by_others(db, week.replace("+00:00", "Z")),
        **await _chrome(request, got, "overview"),
    )
