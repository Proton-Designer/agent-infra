"""The scratch pad on Home (NIGHT-3, item 1): Ayman's own session only. Every press answers with the pad as it is now, and with
why nothing happened when it was refused, so that both are seen where they were pressed."""

from __future__ import annotations

from collections.abc import Awaitable
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse

from hub.auth.deps import AuthContext, get_db
from hub.console import stream_view, timefmt
from hub.console.compress import Compressed
from hub.console.home_next_router import _him, _on, _reader
from hub.console.text import clean
from hub.dashboard.router import render
from hub.domains.mode import board_mode
from hub.rooms.errors import HubError
from hub.scratch.service import DELAYS, NOTE_MAX, Note, Pad

ID = 64
router = APIRouter(
    prefix="/dashboard/home-next/pad",
    tags=["console"],
    include_in_schema=False,
    route_class=Compressed,
    dependencies=[Depends(_on)],
)
WORD = {
    "waiting": "Waiting", "held": "Held", "routing": "Haiku is reading it", "sent": "Handed out", "ask": "Needs you",
    "kept": "A note",
}  # fmt: skip
TONE = {"ask": "warn", "sent": "ok", "routing": "go", "waiting": "go"}


def _goes_in(note: Note, now: datetime) -> str:
    left = int((note.send_at - now).total_seconds())
    if left <= 5:
        return "Goes out now"
    return f"Goes out in {left} s" if left < 60 else f"Goes out in {round(left / 60)} min"


def _overall(n: Note) -> dict[str, str]:
    """A note that went out says in one word what has become of its tasks; any other keeps its own."""
    stages = [r.stage for r in n.routes if r.state == "sent"]
    if n.state != "sent" or not stages:
        return {}
    if all(s == "Done" for s in stages):
        return {"word": "Done", "tone": "ok"}
    if any(
        s in ("Waits for you", "Not picked up", "Failed") or s.startswith("Stuck") for s in stages
    ):
        return {"word": "Needs you", "tone": "warn"}
    if any(s.startswith("Being tried") for s in stages):
        return {"word": "Being tried", "tone": "go"}
    if any(s.startswith("Blocked") for s in stages):
        return {"word": "Blocked", "tone": "go"}
    return {}


def _row(n: Note, now: datetime) -> dict[str, Any]:
    text = n.text.strip()
    return {
        "id": n.id, "text": text, "short": clean(text, 220), "long": len(text) > 220 or "\n" in text, "state": n.state,
        "word": n.said or (_goes_in(n, now) if n.state == "waiting" else WORD[n.state]), "tone": TONE.get(n.state, ""),
        "source": clean(n.source, 60), "sent": timefmt.at12(n.created_at.isoformat()),
        "routes": [
            {
                "id": r.id, "title": clean(r.title, 80), "name": clean(r.name, 80), "chosen": r.chosen, "state": r.state,
                "project": clean(r.project, 80), "guesses": r.guesses, "why": clean(r.why, 200), "task": r.task_id,
                "stage": r.stage, "movable": r.state == "sent" and r.stage in ("", "Not started yet", "Not picked up"),
            }
            for r in n.routes
        ],
    } | _overall(n)  # fmt: skip


async def note_rows(state: Any, now: datetime) -> list[dict[str, Any]]:
    """The pad's notes as its list shows them."""
    return [_row(n, now) for n in await state.pad.notes(now)]


async def pad_data(request: Request, **more: Any) -> dict[str, Any]:
    """What `_pad.html` shows; also asked for by the whole page (home_next_router)."""
    pad: Pad = request.app.state.pad
    now = datetime.now(UTC)
    good, total = await pad.score(now)
    db = get_db(request)
    # the new computer Home decides in Routing; there the pad only says so (a phone has no Routing and keeps the buttons)
    routed = await board_mode(db, request.app.state.settings.board) == "on" and await stream_view.on(db)  # fmt: skip
    return {
        "pad": {
            "notes": [_row(n, now) for n in await pad.notes(now)],
            "who": [{"key": w.key, "name": w.name} for w in await pad.who()],
            "delay": await pad.delay(),
            "delays": DELAYS,
            "score": {"good": good, "all": total},
            "lessons": len(await pad.lessons()),
            "max": NOTE_MAX,
            "routed": routed,
            **more,
        }
    }


async def _answer(request: Request, work: Awaitable[Any], said: str = "") -> HTMLResponse:
    error, status = "", 200
    try:
        got = await work
        said = said.format(got) if said else ""
    except HubError as e:
        error, status, said = str(e.detail), e.status_code, ""
        if status == 409 and "cannot be undone" in error:
            error = "Work on it has started, so it can't be moved here. Open the task to change it."
    page = render(
        request, "console/home/_pad.html", **await pad_data(request, error=error, said=said)
    )
    page.status_code = status
    return page


@router.get("", response_class=HTMLResponse)
async def show(request: Request, ctx: AuthContext = Depends(_reader)) -> HTMLResponse:
    return render(request, "console/home/_pad.html", **await pad_data(request))


@router.get("/lessons", response_class=HTMLResponse)
async def lessons(request: Request, ctx: AuthContext = Depends(_reader)) -> HTMLResponse:
    return render(
        request, "console/home/_pad_lessons.html", rows=await request.app.state.pad.lessons()
    )


@router.post("/add", response_class=HTMLResponse)
async def add(
    request: Request,
    text: str = Form("", max_length=NOTE_MAX + 200),
    ctx: AuthContext = Depends(_him),
) -> HTMLResponse:
    return await _answer(request, request.app.state.pad.add(ctx, text, datetime.now(UTC)))


@router.post("/note", response_class=HTMLResponse)
async def note(
    request: Request,
    id: str = Form(..., max_length=ID),
    do: str = Form(..., max_length=12),
    text: str = Form("", max_length=NOTE_MAX + 200),
    ctx: AuthContext = Depends(_him),
) -> HTMLResponse:
    pad, now = request.app.state.pad, datetime.now(UTC)
    if do == "edit":
        return await _answer(request, pad.edit(ctx, id, text, now))
    if do in ("open", "close"):
        return await _answer(request, pad.editing(ctx, id, do == "open", now))
    work = {"hold": pad.hold, "send": pad.send_now, "remove": pad.remove}.get(do)
    if work is None:
        return HTMLResponse("no such action", 422)
    return await _answer(request, work(ctx, id, now))


@router.post("/route", response_class=HTMLResponse)
async def route(
    request: Request,
    id: str = Form(..., max_length=ID),
    to: str = Form(..., max_length=80),
    ctx: AuthContext = Depends(_him),
) -> HTMLResponse:
    """`to` = who gets it, or `back`: the task is withdrawn and the note is on the pad again."""
    pad, now = request.app.state.pad, datetime.now(UTC)
    if to == "back":
        return await _answer(
            request, pad.take_back(ctx, id, now), "Taken back. Change it and send it again."
        )
    return await _answer(
        request, pad.choose(ctx, id, to, now), "{} has it now. Haiku will remember this."
    )


@router.post("/delay", response_class=HTMLResponse)
async def delay(
    request: Request, minutes: int = Form(...), ctx: AuthContext = Depends(_him)
) -> HTMLResponse:
    return await _answer(request, request.app.state.pad.set_delay(ctx, minutes, datetime.now(UTC)))


@router.post("/forget", response_class=HTMLResponse)
async def forget(
    request: Request, id: str = Form(..., max_length=ID), ctx: AuthContext = Depends(_him)
) -> HTMLResponse:
    await request.app.state.pad.forget(ctx, id)
    return render(
        request, "console/home/_pad_lessons.html", rows=await request.app.state.pad.lessons()
    )
