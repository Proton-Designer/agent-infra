"""The Owners tab of the new Board (docs/board/DESIGN.md, part A): Ayman's own console session only.

While `board_mode` is off every route here answers 404 and writes nothing. As on the present Board a press answers 200 with the
tab's body again, and what came of it stands in the section where he pressed. Removing a domain or a category takes two steps
(hub/console/confirm.py). Presses are audited by hub/domains with ids and counts, never with words.

The "Alerts" button in the tab bar is here too: it answers with itself, so all three tabs can use it."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, Literal, cast

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from hub.auth.deps import AuthContext, get_db
from hub.auth.limiter import client_ip
from hub.board import Board
from hub.console import board_owners_view as view
from hub.console import confirm, service
from hub.console import rules as rules_view
from hub.console.compress import Compressed
from hub.console.text import clean
from hub.dashboard import auth
from hub.dashboard.router import _owner_or_redirect, render
from hub.db.audit import audit
from hub.domains import service as domains
from hub.domains.mode import board_mode
from hub.facts import service as facts
from hub.rooms.errors import HubError
from hub.trust import service as trust

ID, WORD, TEXT = 64, 200, 2_000  # what a form may send; what it may say is checked in hub/domains
_SPEAKER = asyncio.Lock()  # one switch at a time: the list is read, changed and saved as a whole


async def _on(request: Request) -> None:
    if await board_mode(get_db(request), request.app.state.settings.board) == "off":
        raise HTTPException(404, detail={"code": "not_found", "message": "not found"})


router = APIRouter(
    prefix="/dashboard",
    tags=["console"],
    include_in_schema=False,
    route_class=Compressed,
    dependencies=[Depends(_on)],
)


async def _only_him(request: Request, ctx: AuthContext) -> None:
    """The console also lets an agent with the owner tier in. This page does not: who owns what is his alone."""
    if not trust.is_owner(ctx):
        async with get_db(request).write() as c:
            await audit(c, ctx.agent_id, "board.deny", None, {"ip": client_ip(request)}, ok=False)
        raise HTTPException(403, detail={"code": "forbidden", "message": "only Ayman's session"})


async def _him(request: Request, ctx: AuthContext = Depends(auth.owner)) -> AuthContext:
    """A press: him, from this page."""
    await _only_him(request, ctx)
    auth.check_csrf(request)
    await domains.ensure_seeded(get_db(request), request.app.state.settings.board, _now())
    return ctx


def _board(request: Request) -> Board:
    return request.app.state.board


def _now() -> datetime:
    return datetime.now(UTC)


async def _body(request: Request, *, opened: str = "", **more: Any) -> HTMLResponse:
    data = await view.page(_board(request), _now(), opened)
    return render(request, "console/_board_owners.html", **data, **more)


async def _act(
    request: Request,
    at: str,
    do: Callable[[], Awaitable[str]],
    *,
    opened: str = "",
    typed: dict[str, str] | None = None,
) -> HTMLResponse:
    """Do it and show the tab with what came of it at `at`. An empty word = nothing needs saying."""
    ok = True
    try:
        text = await do()
    except HubError as e:
        ok = False
        why: Any = e.detail
        text = str(why["message"] if isinstance(why, dict) else why)
    except (LookupError, sqlite3.IntegrityError):  # gone since the page was drawn
        ok, text = False, "it is no longer there"
    said = {"at": at, "bad": not ok, "text": text if ok else f"Nothing changed: {text}."}
    return await _body(
        request,
        opened=opened,
        said=said if said["text"] else None,
        typed=(typed or {}) if not ok else {},
    )


# ---- the page
@router.get("/board/owners", response_class=HTMLResponse)
async def owners_page(request: Request) -> Response:
    got = await _owner_or_redirect(request)
    if isinstance(got, Response):
        return got
    await _only_him(request, got)
    db = get_db(request)
    await domains.ensure_seeded(db, request.app.state.settings.board, _now())
    async with db.write() as c:
        await audit(
            c, got.agent_id, "dashboard.view", "board.owners", {"ip": client_ip(request)}
        )  # fmt: skip
    bar = await service.status_bar(db, request.app.state, got.agent_id)
    return render(
        request,
        "console/board_owners.html",
        **await view.page(_board(request), _now()),
        **await view.tabs(_board(request), _now(), "owners"),
        bar=bar,
        paused=bar["paused"],
        mode_rows=await rules_view.pill_rows(request, db),
        active="board",
    )


@router.post("/board/alerts", response_class=HTMLResponse)
async def alerts(
    request: Request,
    to: Literal["stop", "resume"] = Form(),
    ctx: AuthContext = Depends(_him),
) -> HTMLResponse:
    b = _board(request)
    await b.reply(f"{to} alerts", _now())
    async with b.db.write() as c:
        await audit(
            c, ctx.agent_id, "board.alerts", None, {"to": to, "ip": client_ip(request)}
        )  # fmt: skip
    return render(request, "console/_board_bell.html", **await view.tabs(b, _now(), "owners"))


# ---- who owns what
@router.post("/board/owners/pick", response_class=HTMLResponse)
async def pick(
    request: Request,
    domain: str = Form(default="", max_length=ID),
    op: Literal["add", "remove", "lead", "same", "own"] = Form(),
    owner: str = Form(default="", max_length=WORD),
    ctx: AuthContext = Depends(_him),
) -> HTMLResponse:
    async def do() -> str:
        await domains.change_owners(
            get_db(request), ctx, domain, op, view.parse_owner(owner), _now()
        )
        return ""

    async with get_db(request).write() as c:
        row = await (
            await c.execute("SELECT parent_id FROM domains WHERE id=?", (domain,))
        ).fetchone()
    return await _act(request, "domains", do, opened=(row["parent_id"] or "") if row else "")


@router.post("/board/owners/domain", response_class=HTMLResponse)
async def add_domain(
    request: Request,
    name: str = Form(default="", max_length=TEXT),
    parent: str = Form(default="", max_length=ID),
    ctx: AuthContext = Depends(_him),
) -> HTMLResponse:
    async def do() -> str:
        await domains.add_domain(get_db(request), ctx, name, _now(), parent_id=parent or None)
        return f"Added: {clean(domains.cleaned(name), domains.NAME_MAX)}."

    return await _act(
        request, "domains", do, opened=parent, typed={f"new-{parent or 'domain'}": name}
    )


@router.post("/board/owners/edit", response_class=HTMLResponse)
async def edit_domain(
    request: Request,
    domain: str = Form(max_length=ID),
    name: str = Form(default="", max_length=TEXT),
    what: str = Form(default="", max_length=TEXT),
    opened: str = Form(default="", max_length=ID),
    ctx: AuthContext = Depends(_him),
) -> HTMLResponse:
    async def do() -> str:
        await domains.edit_domain(get_db(request), ctx, domain, _now(), name=name, description=what)
        return "Saved."

    typed = {f"name-{domain}": name, f"what-{domain}": what}
    return await _act(request, "domains", do, opened=opened, typed=typed)


async def _sure(
    request: Request, ctx: AuthContext, action: str, subject: str, ask: dict[str, Any], ct: str
) -> HTMLResponse | None:
    """None = he has pressed yes on exactly this question. Otherwise the answer: the question, or that it was already done."""
    got = confirm.verdict(ct, action, subject, ctx.agent_id) if ct else "none"
    if got == "ok":
        return None
    if ct:
        await confirm.denied(get_db(request), request, ctx.agent_id, action, "board", got)
    if got == "used":
        return await _body(
            request, said={"at": ask["at"], "bad": True, "text": "That was already done."}
        )
    ask["fields"] = [*ask["fields"], ("ct", confirm.mint(action, subject, ctx.agent_id))]
    said = None
    if ct:
        said = {"at": ask["at"], "bad": True, "text": "Nothing changed: that question ran out. Look again."}  # fmt: skip
    return await _body(request, ask=ask, said=said)


@router.post("/board/owners/remove", response_class=HTMLResponse)
async def remove_domain(
    request: Request,
    domain: str = Form(max_length=ID),
    ct: str = Form(default="", max_length=WORD),
    ctx: AuthContext = Depends(_him),
) -> HTMLResponse:
    async with get_db(request).write() as c:
        found = [d for d in await domains.tree(c) if domain in (d.id, d.parent_id)]
    this = next((d for d in found if d.id == domain), None)
    if this is None:

        async def gone() -> str:
            raise LookupError(domain)

        return await _act(request, "domains", gone)
    parts = len(found) - 1
    lines = [f"Its {parts} part{'s' if parts > 1 else ''} and their owners go with it."] if parts else []  # fmt: skip
    ask = {
        "at": "domains", "what": f"Remove {clean(this.path, 130)}?",
        "lines": [*lines, "Haiku can no longer sort anything into it."], "button": "Remove", "danger": True,
        "action": "/dashboard/board/owners/remove", "fields": [("domain", domain)],
    }  # fmt: skip
    # bound to what would go: a part added meanwhile asks again
    subject = ",".join(sorted(d.id for d in found))
    page = await _sure(request, ctx, "board-domain-remove", subject, ask, ct)
    if page is not None:
        return page

    async def do() -> str:
        await domains.remove_domain(get_db(request), ctx, domain)
        return "Removed."

    return await _act(request, "domains", do)


@router.post("/board/owners/clash", response_class=HTMLResponse)
async def clash(
    request: Request, value: str = Form(max_length=ID), ctx: AuthContext = Depends(_him)
) -> HTMLResponse:
    async def do() -> str:
        await domains.set_clash(get_db(request), ctx, value, _now())
        return "Saved."

    return await _act(request, "clash", do)


@router.post("/board/owners/speaker", response_class=HTMLResponse)
async def speaker(
    request: Request,
    agent: str = Form(max_length=ID),
    to: Literal["on", "off"] = Form(),
    ctx: AuthContext = Depends(_him),
) -> HTMLResponse:
    """Who may speak for him: one switch, saved through facts.set_speakers like the list on the present page."""
    b = _board(request)

    async def do() -> str:
        async with _SPEAKER:
            now_on = set(await trust.speakers(b.db))
            eligible = {
                r["id"]
                for r in await b.db.fetchall(
                    "SELECT id FROM agents WHERE revoked_at IS NULL AND trust_tier != 'external'"
                    " AND kind NOT IN ('human','system')"
                )
            }
            if to == "on" and agent not in eligible:
                raise HubError(422, "a speaker must be a live agent that is not external")
            want = (now_on | {agent}) if to == "on" else (now_on - {agent})
            await facts.set_speakers(b.db, ctx, sorted(want & eligible), _now(), b.facts.tz)
        return f"{clean(agent, 60)} {'may' if to == 'on' else 'may no longer'} speak for you."

    return await _act(request, "speakers", do)


# ---- what counts as important
@router.post("/board/owners/category", response_class=HTMLResponse)
async def add_category(
    request: Request,
    name: str = Form(default="", max_length=TEXT),
    what: str = Form(default="", max_length=TEXT),
    effect: str = Form(default="", max_length=ID),
    ctx: AuthContext = Depends(_him),
) -> HTMLResponse:
    async def do() -> str:
        await domains.add_category(get_db(request), ctx, name, what, effect, _now())
        return f"Added: {clean(domains.cleaned(name), domains.NAME_MAX)}."

    typed = {"cat-name": name, "cat-what": what, "cat-effect": effect}
    return await _act(request, "categories", do, typed=typed)


@router.post("/board/owners/effect", response_class=HTMLResponse)
async def effect(
    request: Request,
    category: str = Form(max_length=ID),
    value: str = Form(max_length=ID),
    ctx: AuthContext = Depends(_him),
) -> HTMLResponse:
    async def do() -> str:
        await domains.set_effect(get_db(request), ctx, category, value)
        return "Saved."

    return await _act(request, "categories", do)


@router.post("/board/owners/entry", response_class=HTMLResponse)
async def entry(
    request: Request,
    category: str = Form(max_length=ID),
    op: Literal["add", "remove"] = Form(),
    name: str = Form(default="", max_length=TEXT),
    ctx: AuthContext = Depends(_him),
) -> HTMLResponse:
    async def do() -> str:
        await domains.change_entry(get_db(request), ctx, category, cast(Any, op), name, _now())
        return ""

    return await _act(request, "categories", do, typed={f"entry-{category}": name})


@router.post("/board/owners/drop", response_class=HTMLResponse)
async def drop_category(
    request: Request,
    category: str = Form(max_length=ID),
    ct: str = Form(default="", max_length=WORD),
    ctx: AuthContext = Depends(_him),
) -> HTMLResponse:
    async with get_db(request).write() as c:
        found = next((x for x in await domains.categories(c) if x.id == category), None)
    if found is None or found.builtin:

        async def no() -> str:
            if found is None:
                raise LookupError(category)
            raise HubError(422, "this one stays: empty its list instead")

        return await _act(request, "categories", no)
    ask = {
        "at": "categories", "what": f"Remove {clean(found.name, 60)}?",
        "lines": [f"Its {len(found.values)} entries go with it."], "button": "Remove", "danger": True,
        "action": "/dashboard/board/owners/drop", "fields": [("category", category)],
    }  # fmt: skip
    page = await _sure(request, ctx, "board-category-remove", category, ask, ct)
    if page is not None:
        return page

    async def do() -> str:
        await domains.remove_category(get_db(request), ctx, category)
        return "Removed."

    return await _act(request, "categories", do)
