"""Rooms and DMs list routes (TASK-130): the New DM picker and the owner's Archive / Unarchive. Owner cookie + CSRF like the rest of
the console; PRIVATE app only. Archive here is the console's own organisation (rooms.console_state): the room keeps working and
nothing is deleted. Audited with the owner as actor."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response

from hub.auth.deps import AuthContext, get_db
from hub.console import channels, chat, pins, rooms_view, search, service
from hub.console.compress import Compressed
from hub.dashboard import auth
from hub.dashboard.router import _owner_or_redirect, render

router = APIRouter(
    prefix="/dashboard", tags=["console"], include_in_schema=False, route_class=Compressed
)


@router.get("/dm", response_class=HTMLResponse)
async def dm_picker(request: Request) -> Response:
    """New DM: pick an agent by name; the existing /dm/{agent} page opens the conversation or its first-message composer."""
    got = await _owner_or_redirect(request)
    if isinstance(got, Response):
        return got
    db = get_db(request)
    bar = await service.status_bar(db, request.app.state, got.agent_id, None)
    return render(
        request,
        "console/dm_pick.html",
        agents=await rooms_view.agent_picker(db, got.agent_id),
        bar=bar,
        paused=bar["paused"],
        active="channels",
    )


async def _set(request: Request, room_id: str, ctx: AuthContext, state: str) -> Response:
    auth.check_csrf(request)
    if not await rooms_view.set_state(get_db(request), ctx.agent_id, room_id, state):
        raise HTTPException(404, detail={"code": "not_found", "message": "no such room"})
    return Response(status_code=204, headers={"HX-Redirect": "/dashboard/channels"})


@router.post("/channels/{room_id}/archive")
async def archive_room(
    room_id: str, request: Request, ctx: AuthContext = Depends(auth.owner)
) -> Response:
    return await _set(request, room_id, ctx, "archived")


@router.post("/channels/{room_id}/unarchive")
async def unarchive_room(
    room_id: str, request: Request, ctx: AuthContext = Depends(auth.owner)
) -> Response:
    return await _set(request, room_id, ctx, "visible")


# ---------------------------------------------------------------- the Chat tab pane and pinning (TASK-191)
@router.get("/chat/fold/{key}", response_class=HTMLResponse)
async def chat_fold(
    key: Literal["a2a", "archive"], request: Request, ctx: AuthContext = Depends(auth.owner)
) -> HTMLResponse:
    """The rows of one closed fold of the Chat list (the page leaves them out), as they are now."""
    from hub.console import chat
    from hub.dashboard.router import render as render_

    view = await chat.chat_view(get_db(request), ctx.agent_id)
    rows = next(f["rows"] for f in view["folds"] if f["key"] == key)
    return render_(request, "console/_chat_fold.html", rows=rows, open="")


@router.get("/chat/pane/{room_id}", response_class=HTMLResponse)
async def chat_pane(
    room_id: str,
    request: Request,
    m: str = Query("", max_length=64),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    """The open conversation alone (what a click on a chat row swaps in). Opening it reads it; audited like the room page."""
    from hub.auth.audit import audit
    from hub.auth.limiter import client_ip
    from hub.dashboard.router import render as render_

    db = get_db(request)
    v = await rooms_view.build(db, ctx.agent_id, only=room_id)  # one room, not the whole list
    row = next((r for s in v["sections"] for r in s["rows"] if r["id"] == room_id), None)
    p = await chat.pane(db, ctx.agent_id, room_id, row, at=m)
    if p is None:
        raise HTTPException(404, detail={"code": "not_found", "message": "no such room"})
    async with db.write() as c:
        await audit(
            c, ctx.agent_id, "dashboard.view", f"room:{room_id}", {"ip": client_ip(request)}
        )
    return render_(request, "console/_chat_pane.html", pane=p, landing=False)


@router.get("/chat/more/{room_id}", response_class=HTMLResponse)
async def chat_more(
    room_id: str,
    request: Request,
    before: int = Query(0, ge=0),
    after: int = Query(0, ge=0),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    """NIGHT-7, item 3: the messages before (or after) those on screen. It marks nothing read: what is fetched here is older than what
    the open conversation already read, or gets read when the newest are shown."""
    db = get_db(request)
    member = await db.fetchone(
        "SELECT (SELECT 1 FROM members WHERE room_id = r.id AND agent_id = ?) AS mine FROM rooms r WHERE r.id = ?",
        (ctx.agent_id, room_id),
    )
    if member is None:
        raise HTTPException(404, detail={"code": "not_found", "message": "no such room"})
    part = await channels.stretch(db, room_id, before=before, after=after)
    return render(request, "console/_chat_more.html", part=part, mine=bool(member["mine"]))


@router.get("/chat/find", response_class=HTMLResponse)
async def chat_find(
    request: Request, q: str = Query("", max_length=200), ctx: AuthContext = Depends(auth.owner)
) -> HTMLResponse:
    """Messages that hold the words typed in the search box of the chat list."""
    hits = await search.said(get_db(request), ctx.agent_id, q, 40)
    return render(request, "console/_chat_hits.html", hits=hits)


@router.post("/chat/read-all")
async def chat_read_all(request: Request, ctx: AuthContext = Depends(auth.owner)) -> Response:
    auth.check_csrf(request)
    await chat.read_all(get_db(request), ctx.agent_id)
    return Response(status_code=204, headers={"HX-Redirect": "/dashboard/channels"})


@router.post("/chat/read/{room_id}")
async def chat_read(
    room_id: str, request: Request, ctx: AuthContext = Depends(auth.owner)
) -> Response:
    """The client confirms the conversation is actually on screen (the desktop landing): only now is it read. Owner + CSRF."""
    auth.check_csrf(request)
    db = get_db(request)
    room = await channels.room_detail(db, room_id, ctx.agent_id)
    if room is None:
        raise HTTPException(404, detail={"code": "not_found", "message": "no such room"})
    await chat.read_room(db, ctx.agent_id, room, room_id)
    return Response(status_code=204)


@router.post("/chat/pin/{room_id}")
async def pin_chat(
    room_id: str,
    request: Request,
    on: str = Form(default="1", max_length=1),
    ctx: AuthContext = Depends(auth.owner),
) -> Response:
    """Pin (on=1) or unpin (on=0) one chat. Owner session + CSRF; the room must exist."""
    auth.check_csrf(request)
    db = get_db(request)
    if not await db.fetchone("SELECT 1 FROM rooms WHERE id = ?", (room_id,)):
        raise HTTPException(404, detail={"code": "not_found", "message": "no such room"})
    await pins.set_pins(db, ctx.agent_id, [room_id], on == "1")
    return Response(status_code=204, headers={"HX-Redirect": f"/dashboard/channels/{room_id}"})


# ---------------------------------------------------------------- bulk actions, delete, retention settings (TASK-187)
import hashlib  # noqa: E402
from datetime import UTC, datetime  # noqa: E402
from pathlib import Path  # noqa: E402

from hub.console import confirm as step2  # noqa: E402
from hub.console import retention  # noqa: E402
from hub.messages.attachments import attachments_root  # noqa: E402

MAX_BULK = 200


def _root(request: Request) -> Path:
    return attachments_root(request.app.state.settings)


def _subject(ids: list[str]) -> str:
    return "bulk-" + hashlib.sha256("\x1f".join(sorted(ids)).encode()).hexdigest()[:32]


async def _delete_panel(
    request: Request, ids: list[str], ctx: AuthContext, note: str = ""
) -> HTMLResponse:
    db = get_db(request)
    rows, total, protected = [], 0, []
    owner_dms = 0
    view = await rooms_view.build(db, ctx.agent_id)
    by_id = {r["id"]: r for s in view["sections"] for r in s["rows"]}
    for rid in ids:
        why = await retention.protection(db, rid)
        if why:
            protected.append({"id": rid, "label": by_id.get(rid, {}).get("label", rid), "why": why})
            continue
        r = by_id.get(rid)
        c = await retention.counts(db, rid)
        total += c["messages"]
        owner_dms += 1 if r and r["dm"] and r["owner_in"] else 0
        rows.append({"id": rid, "label": r["label"] if r else rid, "messages": c["messages"]})
    keep = [r["id"] for r in rows]
    return render(
        request,
        "console/_chat_delete_confirm.html",
        rooms=rows,
        protected=protected,
        total=total,
        owner_dms=owner_dms,
        ids=keep,
        ct=step2.mint("chat-delete", _subject(keep), ctx.agent_id) if keep else "",
        note=note,
    )


@router.post("/channels/bulk", response_class=HTMLResponse)
async def bulk(
    request: Request,
    action: str = Form(max_length=12),
    ids: list[str] = Form(default=[]),
    confirm: str = Form(default="", max_length=5),
    ct: str = Form(default="", max_length=80),
    ctx: AuthContext = Depends(auth.owner),
) -> Response:
    """Archive / Unarchive / Delete the selected rooms. Archive and unarchive are immediate (reversible); delete is two-step enforced on
    the server: a POST without a valid `ct` for exactly this selection only renders the confirm panel and changes nothing."""
    auth.check_csrf(request)
    ids = [i for i in dict.fromkeys(ids) if 0 < len(i) <= 200][:MAX_BULK]
    if action not in ("archive", "unarchive", "delete", "pin", "unpin") or not ids:
        raise HTTPException(
            422, detail={"code": "invalid", "message": "pick at least one chat and an action"}
        )
    db = get_db(request)
    if action in ("pin", "unpin"):  # TASK-191: from the bulk bar; immediate and reversible
        await pins.set_pins(db, ctx.agent_id, ids, action == "pin")
        return Response(status_code=204, headers={"HX-Redirect": "/dashboard/channels"})
    if action in ("archive", "unarchive"):
        for rid in ids:
            if action == "archive" and await retention.protection(db, rid):
                continue  # a system feed or a running team's room is not filed away by hand either
            await rooms_view.set_state(
                db, ctx.agent_id, rid, "archived" if action == "archive" else "visible"
            )
        return Response(status_code=204, headers={"HX-Redirect": "/dashboard/channels"})
    if confirm != "yes":
        return await _delete_panel(request, ids, ctx)
    live = [i for i in ids if not await retention.protection(db, i)]
    v = step2.verdict(ct, "chat-delete", _subject(live), ctx.agent_id)
    if v != "ok":
        await step2.denied(db, request, ctx.agent_id, "chat-delete", _subject(live), v)
        if v == "used":
            return render(request, "console/_confirm_used.html")
        return await _delete_panel(request, ids, ctx)
    done = await retention.delete_rooms(db, ctx.agent_id, live, _root(request))
    return Response(
        status_code=204,
        headers={"HX-Redirect": "/dashboard/channels"}
        | ({"HX-Trigger": "chat-deleted"} if done["deleted"] else {}),
    )


async def _retention_panel(request: Request, ctx: AuthContext, **extra: object) -> HTMLResponse:
    cfg = await retention.load(get_db(request))
    return render(request, "console/_chat_retention.html", cfg=cfg, **extra)


@router.get("/chat/retention", response_class=HTMLResponse)
async def retention_card(request: Request, ctx: AuthContext = Depends(auth.owner)) -> HTMLResponse:
    return await _retention_panel(request, ctx, saved=False, error="", preview=None)


@router.post("/chat/retention", response_class=HTMLResponse)
async def retention_save(
    request: Request,
    archive_days: str = Form(default="", max_length=8),
    delete_days: str = Form(default="", max_length=8),
    auto_archive: str = Form(default="", max_length=4),
    owner_rooms: str = Form(default="", max_length=4),
    auto_delete: str = Form(default="", max_length=4),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    auth.check_csrf(request)
    cfg, err = retention.parse(
        {
            "archive_days": archive_days,
            "delete_days": delete_days,
            "auto_archive": auto_archive,
            "owner_rooms": owner_rooms,
            "auto_delete": auto_delete,
        }
    )
    if cfg is None:
        return await _retention_panel(request, ctx, saved=False, error=err, preview=None)
    await retention.save(get_db(request), ctx.agent_id, cfg)
    return await _retention_panel(request, ctx, saved=True, error="", preview=None)


@router.post("/chat/retention/preview", response_class=HTMLResponse)
async def retention_preview(
    request: Request, ctx: AuthContext = Depends(auth.owner)
) -> HTMLResponse:
    """Dry run: what a run would do right now with the SAVED settings. Nothing changes."""
    auth.check_csrf(request)
    db = get_db(request)
    p = await retention.plan(db, ctx.agent_id)
    msgs = sum(r["n_messages"] for r in p["delete"])
    preview = {
        "archive": len(p["archive"]), "reopen": len(p["reopen"]), "delete": len(p["delete"]), "messages": msgs,
        "names": [r["label"] for r in (p["archive"] + p["delete"])][:8],
        "ct": step2.mint("chat-retention-run", "now", ctx.agent_id),
    }  # fmt: skip
    return await _retention_panel(request, ctx, saved=False, error="", preview=preview)


@router.post("/chat/retention/run", response_class=HTMLResponse)
async def retention_run(
    request: Request,
    ct: str = Form(default="", max_length=80),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    auth.check_csrf(request)
    db = get_db(request)
    v = step2.verdict(ct, "chat-retention-run", "now", ctx.agent_id)
    if v != "ok":
        await step2.denied(db, request, ctx.agent_id, "chat-retention-run", "now", v)
        return await _retention_panel(
            request, ctx, saved=False, error="Preview first, then confirm the run.", preview=None
        )
    out = await retention.run(db, ctx.agent_id, ctx.agent_id, _root(request), datetime.now(UTC))
    return await _retention_panel(request, ctx, saved=False, error="", preview=None, ran=out)
