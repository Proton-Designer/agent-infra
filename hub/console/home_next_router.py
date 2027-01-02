"""The new Home of the Board (docs/board/DESIGN-B.md, section 4): Ayman's own console session only.

While `board_mode` is off every route here answers 404 and writes nothing. `shadow`: the page is at /dashboard/home-next beside
the present Home. `on`: /dashboard shows it (hub/console/router.overview_page).

A press answers with the page body again (and the counts of the menu out of band). One made in a panel that stays open answers
with the panel, the body out of band. A press that failed answers with its status and says why where he pressed: inside the panel
it came from, else above the page (static/home-next.js lets htmx show those)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from hub.agents import personas, personas_requests
from hub.agents import service as agent_rows
from hub.auth.deps import AuthContext, get_db
from hub.auth.limiter import client_ip
from hub.console import blocker_pass, home, home_decisions, needs_card, stream_view
from hub.console import board_owners_view as owners_view
from hub.console import home_next_view as view
from hub.console.compress import Compressed
from hub.console.text import clean
from hub.dashboard import auth
from hub.dashboard.router import _owner_or_redirect, render
from hub.db.audit import audit
from hub.db.conn import Database
from hub.domains import service as domains
from hub.domains.mode import board_mode
from hub.limits import get_limits
from hub.messages import service as messages
from hub.projects import asks
from hub.projects import service as projects
from hub.rooms.errors import HubError
from hub.sorter import learning
from hub.teams import ask_owner
from hub.trust import service as trust

ID, KEY, SEEN, TEXT = 64, 200, 64, 2_000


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
    """The console also lets an agent with the owner tier in. This page does not: what waits for him is his alone."""
    if not trust.is_owner(ctx):
        async with get_db(request).write() as c:
            await audit(c, ctx.agent_id, "board.deny", None, {"ip": client_ip(request)}, ok=False)
        raise HTTPException(403, detail={"code": "forbidden", "message": "only Ayman's session"})


async def _reader(request: Request, ctx: AuthContext = Depends(auth.owner)) -> AuthContext:
    await _only_him(request, ctx)
    return ctx


async def _him(request: Request, ctx: AuthContext = Depends(auth.owner)) -> AuthContext:
    """A press: him, from this page."""
    await _only_him(request, ctx)
    auth.check_csrf(request)
    return ctx


async def _load(request: Request, ctx: AuthContext) -> view.Ctx:
    return await view.load(
        get_db(request), request.app.state, ctx, request.cookies.get(auth.COOKIE, ""),
        hidden=request.headers.get("x-home-hidden") == "1",
    )  # fmt: skip


async def _body_data(request: Request, v: view.Ctx) -> dict[str, Any]:
    from hub.console.news_router import side as news_side
    from hub.console.scratch_router import pad_data

    owner = request.headers.get("x-home-owner", "")[:KEY]
    work = request.headers.get("x-home-part") == "work"
    b = await view.body(v, owner=owner) | {"news": await news_side(request)}
    if not work and await stream_view.on(v.db):
        b["stream"] = await stream_view.build(
            v.db, v.ctx.agent_id, v.rows, [p for p in v.open if p.state != "done"], v.now
        )
        b["count"] = b["stream"]["count"]  # one number everywhere: what needs an answer
        b["teams"] = view.team_cards(v, b["stream"]["ask"])
        # only a chat row can be "only to read", and each of those may be dismissed
        b["read_dismissable"] = [x["row"] for x in b["stream"]["read"] if x["row"]]
        b["chat_waits"] = await home.chat_waits(v.db, v.now)
        b["phone_on"] = await stream_view.on(v.db, stream_view.PHONE_KEY)
        pad = (await pad_data(request))["pad"]
        b["decisions"], b["routing"] = await home_decisions.lists(v, b["stream"]["ask"], pad)
        b["pad_who"] = pad["who"]
        # item 19: with the blocker pass on, by what is urgent and what can wait (else one group with no heading)
        b["groups"], b["whenever"] = blocker_pass.sections(b["decisions"])
        b["count"] = len(b["decisions"]) + len(b["routing"])  # each once, in one list
        b["headline"] = home_decisions.headline(len(b["decisions"]), len(b["routing"]))
        b["news_lines"] = home_decisions.news_lines(b["news"])
        b["sorting_on"] = await request.app.state.board.sorting.mode() == "on"
    return {
        "b": b,
        "part": "work" if work else "",
        "show_hidden": request.headers.get("x-home-hidden") == "1",
    }


def _why(e: HubError | HTTPException) -> str:
    d: Any = e.detail
    return str(d.get("message", "refused") if isinstance(d, dict) else d)


async def _body(
    request: Request, ctx: AuthContext, *, status: int = 200, oob: bool = True, **more: Any
) -> HTMLResponse:
    data = await _body_data(request, await _load(request, ctx))
    page = render(request, "console/home/_answer.html", badges=oob, **data, **more)
    page.status_code = status
    return page


async def _panel(
    request: Request,
    ctx: AuthContext,
    build: Callable[[view.Ctx], Awaitable[tuple[str, dict[str, Any]]]],
    *,
    status: int = 200,
    with_body: bool = False,
    **more: Any,
) -> HTMLResponse:
    v = await _load(request, ctx)
    name, x = await build(v)
    extra: dict[str, Any] = {}
    if with_body:
        extra = await _body_data(request, v)
    page = render(
        request, "console/home/_panel.html", panel=f"console/home/{name}", x=x,
        with_body=with_body, **extra, **more,
    )  # fmt: skip
    page.status_code = status
    return page


def _ask_of(key: str) -> Callable[[view.Ctx], Awaitable[tuple[str, dict[str, Any]]]]:
    async def build(v: view.Ctx) -> tuple[str, dict[str, Any]]:
        return "_ask.html", await view.ask_panel(v, key)

    return build


def _item_of(item_id: str) -> Callable[[view.Ctx], Awaitable[tuple[str, dict[str, Any]]]]:
    async def build(v: view.Ctx) -> tuple[str, dict[str, Any]]:
        return "_item.html", view.item_panel(v, item_id)

    return build


def _project_of(pid: str, tab: str) -> Callable[[view.Ctx], Awaitable[tuple[str, dict[str, Any]]]]:
    async def build(v: view.Ctx) -> tuple[str, dict[str, Any]]:
        return "_project.html", await view.project_panel(v, pid, tab)

    return build


def _new_of(typed: dict[str, str]) -> Callable[[view.Ctx], Awaitable[tuple[str, dict[str, Any]]]]:
    async def build(v: view.Ctx) -> tuple[str, dict[str, Any]]:
        return "_new.html", view.new_panel(v, typed)

    return build


def _retarget(page: HTMLResponse) -> HTMLResponse:
    """A failed press of a panel says why in the panel, not where its success would have gone."""
    page.headers["HX-Retarget"] = "#hx-panel"
    page.headers["HX-Reswap"] = "outerHTML"
    return page


# ---- the page and its panels
def say_count(bar: dict[str, Any], count: int) -> None:
    """The menu's badge and the pill in the top bar say what the page says (in shadow mode the hub counts the present card)."""
    bar["needs"] = count
    for p in bar.get("pills") or []:
        if p.get("key") == "needs":
            if p["value"] != str(count):
                p["value"], p["warn"], p["tip"] = str(count), count > 0, home.needs_tip(count)


async def _seeded(request: Request) -> None:
    """The domain pickers of this page have something to pick: the same seeding as Board > Owners (nothing while the board is
    off, and never a second time)."""
    await domains.ensure_seeded(
        get_db(request), request.app.state.settings.board, datetime.now(UTC)
    )


async def work_context(request: Request, ctx: AuthContext) -> dict[str, Any]:
    """The projects, as the Work page shows them (NIGHT-1 item 37). Nothing while the new menu is off: Home had none then."""
    if await board_mode(get_db(request), request.app.state.settings.board) != "on":
        return {}
    await _seeded(request)
    return await _body_data(request, await _load(request, ctx)) | {"part": "work"}


async def page_context(request: Request, ctx: AuthContext) -> dict[str, Any]:
    """Everything `console/home/page.html` needs besides the console's own frame."""
    from hub.console.home_page import _mentionable, latest_reply
    from hub.console.scratch_router import pad_data

    db = get_db(request)
    await _seeded(request)
    data = await _body_data(request, await _load(request, ctx))
    return (
        data
        | await pad_data(request)
        | {
            "mentionable": await _mentionable(db),
            "reply": await latest_reply(db, ctx.agent_id),
        }
    )


@router.get("/home-next", response_class=HTMLResponse)
async def page(request: Request) -> Response:
    got = await _owner_or_redirect(request)
    if isinstance(got, Response):
        return got
    await _only_him(request, got)
    async with get_db(request).write() as c:
        await audit(
            c, got.agent_id, "dashboard.view", "home.next", {"ip": client_ip(request)}
        )  # fmt: skip
    from hub.console.router import _chrome

    chrome = await _chrome(request, got, "overview")
    data = await page_context(request, got)
    say_count(chrome["bar"], data["b"]["count"])
    return render(request, "console/home/page.html", **data, **chrome)


@router.post("/home-next/style")
async def style(
    request: Request,
    to: Literal["stream", "old", "phone", "phone-old"] = Form(),
    ctx: AuthContext = Depends(_him),
) -> Response:
    """Which Home he sees: the stream or the one before it; on a phone, the four screens or the page before them."""
    if to.startswith("phone"):
        await stream_view.choose(get_db(request), to == "phone", stream_view.PHONE_KEY)
    else:
        await stream_view.choose(get_db(request), to == "stream")
    async with get_db(request).write() as c:
        await audit(c, ctx.agent_id, "dashboard.home_style", to, {"ip": client_ip(request)})
    return Response(status_code=204, headers={"HX-Refresh": "true"})


@router.get("/home-next/body", response_class=HTMLResponse)
async def body(request: Request, ctx: AuthContext = Depends(_reader)) -> HTMLResponse:
    return await _body(request, ctx)


@router.get("/home-next/phone", response_class=HTMLResponse)
async def phone_data(request: Request, ctx: AuthContext = Depends(_reader)) -> HTMLResponse:
    """What the four screens of a phone show. Only the phone asks, so the page itself says nothing twice."""
    data = await _body_data(request, await _load(request, ctx))
    b = data["b"]
    if not b.get("stream") or not b["phone_on"]:
        return HTMLResponse('<div id="ph-data" hidden data-off="1"></div>')
    b["phone"] = stream_view.phone(b)
    return render(request, "console/home/_phone_data.html", **data)


@router.get("/home-next/ask/{key}", response_class=HTMLResponse)
async def ask_page(request: Request, key: str, ctx: AuthContext = Depends(_reader)) -> HTMLResponse:
    return await _panel(request, ctx, _ask_of(key[:KEY]))


async def _card(
    request: Request, ctx: AuthContext, key: str, *, status: int = 200, error: str = ""
) -> HTMLResponse:
    v = await _load(request, ctx)
    row = next((r for r in v.rows if r["key"] == key), None)
    if row and row.get("href"):  # a sign-in: no task behind it, one link
        x: dict[str, Any] = {"gone": False, "link": True, "item": row}
    else:
        x = await view.ask_panel(v, key)
    if x.get("item") and not x.get("link"):  # the title as the stream says it: no "(spec: …)" in it
        x["item"] = x["item"] | {"title": stream_view.tidy(x["item"]["title"])}
    if x.get("project"):
        x["project"] = x["project"] | {"name": stream_view.tidy(x["project"]["name"])}
    under, likely = "", []
    if x.get("item") and not x.get("board") and not x.get("link"):
        under = stream_view.under(x["item"], v.now)
        if x["item"]["kind"] == "Assign":
            idle = {t["name"] for t in view.team_cards(v) if t["word"] == "Idle"}
            likely = stream_view.likely(x, idle)
    page = render(
        request, "console/home/_phcard.html", x=x, key=key, error=error, under=under, likely=likely
    )
    page.status_code = status
    return page


@router.get("/home-next/card/{key}", response_class=HTMLResponse)
async def card_page(
    request: Request, key: str, ctx: AuthContext = Depends(_reader)
) -> HTMLResponse:
    """One question as the phone's card: the drawer's data in a smaller frame."""
    return await _card(request, ctx, key[:KEY])


@router.get("/home-next/item/{item_id}", response_class=HTMLResponse)
async def item_page(
    request: Request, item_id: str, ctx: AuthContext = Depends(_reader)
) -> HTMLResponse:
    return await _panel(request, ctx, _item_of(item_id[:ID]))


async def pressed(request: Request, said: dict[str, Any]) -> HTMLResponse:
    """What a press of the Board's (hub/console/board_router.py, which checked who pressed) made on Home: the page again."""
    ctx = await auth.owner(request)
    return await _body(request, ctx, **{"error" if said["bad"] else "sent": said["text"]})


@router.get("/home-next/project/new", response_class=HTMLResponse)
async def new_page(request: Request, ctx: AuthContext = Depends(_reader)) -> HTMLResponse:
    await _seeded(request)
    return await _panel(request, ctx, _new_of({}))


@router.get("/home-next/project/{pid}", response_class=HTMLResponse)
async def project_page(
    request: Request, pid: str, tab: str = "tasks", ctx: AuthContext = Depends(_reader)
) -> HTMLResponse:
    return await _panel(request, ctx, _project_of(pid[:ID], tab[:20]))


# ---- what waits for him
async def _shown(request: Request, ctx: AuthContext, item: str, seen: str) -> dict[str, Any]:
    return await needs_card.shown_item(
        get_db(request), request.app.state, ctx.agent_id, item,
        request.cookies.get(auth.COOKIE, ""), seen, datetime.now(UTC),
    )  # fmt: skip


async def _on_card(
    request: Request, ctx: AuthContext, key: str, e: HubError | HTTPException
) -> HTMLResponse:
    """A refused press on the phone's card says why on the card."""
    page = await _card(request, ctx, key, status=e.status_code, error=f"Not done: {_why(e)}")
    page.headers["HX-Retarget"], page.headers["HX-Reswap"] = "#ph-card", "innerHTML"
    return page


async def _needs_press(
    request: Request,
    ctx: AuthContext,
    key: str,
    from_panel: bool,
    do: Callable[[], Awaitable[str]],
    *,
    typed: str = "",
) -> HTMLResponse:
    """A press on a row or in its panel: the body again with what came of it, or the panel saying why nothing happened."""
    try:
        said = await do()
    except (HubError, HTTPException) as e:
        status = e.status_code
        if request.headers.get("x-home-card"):
            return await _on_card(request, ctx, key, e)
        if from_panel:
            return _retarget(
                await _panel(
                    request,
                    ctx,
                    _ask_of(key),
                    status=status,
                    error=f"Not done: {_why(e)}",
                    typed=typed,
                )  # fmt: skip
            )
        return await _body(request, ctx, status=status, error=f"Not done: {_why(e)}")
    return await _body(request, ctx, sent=said)


def _in_panel(request: Request) -> bool:
    return request.headers.get("x-home-panel") == "1"


@router.post("/home-next/act", response_class=HTMLResponse)
async def act(request: Request, ctx: AuthContext = Depends(_him)) -> HTMLResponse:
    """A button on a task. Who acts comes from the session, never from the form."""
    form = {k: str(v)[:4000] for k, v in (await request.form()).items()}

    async def do() -> str:
        return await needs_card.act(
            get_db(request), request.app.state, ctx, form.get("task_id", "")[:40], form.get("action", "")[:12], form,
            datetime.now(UTC), request.cookies.get(auth.COOKIE, ""),
        )  # fmt: skip

    return await _needs_press(request, ctx, form.get("key", "")[:KEY], _in_panel(request), do)


@router.post("/home-next/answer", response_class=HTMLResponse)
async def answer(
    request: Request,
    ask_id: str = Form(max_length=ID),
    choice: int = Form(ge=0, le=4),
    ctx: AuthContext = Depends(_him),
) -> HTMLResponse:
    """His one tap on an agent's question (TASK-241)."""

    async def do() -> str:
        await ask_owner.answer(get_db(request), request.app.state, ctx, ask_id, choice)
        return "Answer sent."

    return await _needs_press(request, ctx, f"ask:{ask_id}", _in_panel(request), do)


@router.post("/home-next/reply", response_class=HTMLResponse)
async def reply(
    request: Request,
    key: str = Form(max_length=KEY),
    seen: str = Form(default="", max_length=SEEN),
    text: str = Form(default="", max_length=TEXT),
    ctx: AuthContext = Depends(_him),
) -> HTMLResponse:
    """His own words. To a question: his message to the asker, the question stays open. To an agent's messages: a message to
    that agent, and the row goes until something new happens. To a waiting directive: a message to its lead."""
    db, words = get_db(request), text.strip()
    try:
        if not words:
            raise HubError(422, "write something first")
        shown = await _shown(request, ctx, key, seen)
        if key.startswith("ask:"):
            await asks.reply(db, request.app.state, ctx, key[4:], words)
            return await _panel(request, ctx, _ask_of(key), said="Sent.")
        if key.startswith("agent:"):
            sent = await messages.send_dm(
                db, ctx, view.agent_of(key), words, limits=get_limits(request.app.state)
            )
            await messages.notify_committed(request.app.state, db, sent, ctx.agent_id)
            async with db.write() as c:
                await audit(
                    c, ctx.agent_id, "console.dm", view.agent_of(key),
                    {"message": sent["id"], "ip": client_ip(request), "via": "home"},
                )  # fmt: skip
            await home.done(db, ctx, key, shown=shown)
        elif key.startswith("directive:"):
            await projects.message(db, request.app.state, ctx, key.split(":")[1], words)
        else:
            raise HubError(422, "this one takes no message")
    except (HubError, HTTPException) as e:
        return _retarget(
            await _panel(
                request,
                ctx,
                _ask_of(key),
                status=e.status_code,
                error=f"Not sent: {_why(e)}",
                typed=text,
            )  # fmt: skip
        )
    return await _body(request, ctx, sent="Sent.")


@router.post("/home-next/snooze", response_class=HTMLResponse)
async def snooze(
    request: Request,
    key: str = Form(max_length=KEY),
    until: str = Form(max_length=20),
    seen: str = Form(default="", max_length=SEEN),
    ctx: AuthContext = Depends(_him),
) -> HTMLResponse:
    async def do() -> str:
        await _shown(request, ctx, key, seen)  # putting it away is bound to what he saw of it too
        await home.snooze(get_db(request), ctx, key, until, app_state=request.app.state)
        return ""

    return await _needs_press(request, ctx, key, _in_panel(request), do)


@router.post("/home-next/done", response_class=HTMLResponse)
async def done(
    request: Request,
    key: str = Form(max_length=KEY),
    seen: str = Form(default="", max_length=SEEN),
    ctx: AuthContext = Depends(_him),
) -> HTMLResponse:
    """Dismiss: until something new happens on it."""

    async def do() -> str:
        shown = await _shown(request, ctx, key, seen)
        await home.done(get_db(request), ctx, key, shown=shown)
        return ""

    return await _needs_press(request, ctx, key, _in_panel(request), do)


@router.post("/home-next/dismiss-all", response_class=HTMLResponse)
async def dismiss_all(
    request: Request,
    item: list[str] = Form(default=[], max_length=200),
    ctx: AuthContext = Depends(_him),
) -> HTMLResponse:
    """Exactly the items that were shown (`key|stamp` each); one that changed meanwhile stays."""
    db = get_db(request)
    pairs = [(k, s) for k, _, s in (x[:300].partition("|") for x in item)]
    found = await needs_card.shown_items(
        db, request.app.state, ctx.agent_id, request.cookies.get(auth.COOKIE, ""), pairs, datetime.now(UTC)
    )  # fmt: skip
    try:
        for row in found:
            await home.done(db, ctx, row["key"], shown=row)
    except HubError as e:
        return await _body(request, ctx, status=e.status_code, error=f"Not done: {_why(e)}")
    left = len(pairs) - len(found)
    error = f"{left} changed since you saw them and stayed: read them again" if left else ""
    return await _body(request, ctx, status=409 if left else 200, error=error)


# ---- projects
async def _names(request: Request, pid: str) -> str:
    v_project = await projects.get(get_db(request), pid)
    if v_project is None or not v_project.owners:
        return ""
    from hub.domains import service as domains

    async with get_db(request).write() as c:
        choices = await domains.choices(c, datetime.now(UTC), outside=True)
    names = [
        "You" if o.kind == "me" else n
        for o, n in zip(v_project.owners, owners_view.names(v_project.owners, choices), strict=True)
    ]
    return view.people(names)


async def _owner_toast(request: Request, pid: str, change: str) -> dict[str, str]:
    who = await _names(request, pid)
    if not who:
        return {"text": "Nobody owns it now.", "change": change}
    verb = "have" if " and " in who else "has"
    return {"text": f"{who} {verb} it now.", "change": change}


@router.post("/home-next/chat-name", response_class=HTMLResponse)
async def chat_name(
    request: Request,
    request_id: str = Form(max_length=ID),
    answer: str = Form(max_length=8),
    ctx: AuthContext = Depends(_him),
) -> HTMLResponse:
    """CHAT-NAMES: his one tap on a name a chat asked for."""
    try:
        done = await personas_requests.decide(get_db(request), ctx.agent_id, request_id, answer)
    except (personas.PersonaError, agent_rows.AgentError) as e:
        if request.headers.get("x-home-card"):
            return await _on_card(
                request, ctx, f"chatname:{request_id}", HTTPException(e.status, e.message)
            )
        return _retarget(
            await _panel(
                request, ctx, _ask_of(f"chatname:{request_id}"), status=e.status, error=f"Not done: {e.message}"
            )
        )  # fmt: skip
    said = (
        f"{done['name']} gets no name." if answer == "no" else f"{done['name']} has its name now."
    )
    return await _body(request, ctx, toast={"text": said, "change": None})


@router.post("/home-next/give", response_class=HTMLResponse)
async def give(
    request: Request,
    project: str = Form(max_length=ID),
    owner: str = Form(max_length=KEY),
    ctx: AuthContext = Depends(_him),
) -> HTMLResponse:
    """One of the offered owners of a project that has none. Somebody else gave it away meanwhile: nothing changes."""
    db, key = get_db(request), f"assign:{project}"
    try:
        who = owners_view.parse_owner(owner)
        if who is None:
            raise HubError(404, "it is no longer there")
        change = await projects.change_owners(
            db, request.app.state, ctx, project, "add", who, datetime.now(UTC), if_free=True
        )
    except HubError as e:
        if request.headers.get("x-home-card"):
            return await _on_card(request, ctx, key, e)
        return _retarget(
            await _panel(request, ctx, _ask_of(key), status=e.status_code, error=f"Not done: {_why(e)}")
        )  # fmt: skip
    return await _body(request, ctx, toast=await _owner_toast(request, project, change))


@router.post("/home-next/owners", response_class=HTMLResponse)
async def owners(
    request: Request,
    project: str = Form(max_length=ID),
    op: Literal["add", "remove", "lead", "same", "own"] = Form(),
    owner: str = Form(default="", max_length=KEY),
    panel: str = Form(default="", max_length=20),
    ctx: AuthContext = Depends(_him),
) -> HTMLResponse:
    """The owner menu: on a row of the page, or (`panel`) in an open panel, which then stays open."""
    db = get_db(request)
    error, status, toast = "", 200, None
    try:
        change = await projects.change_owners(
            db, request.app.state, ctx, project, op, owners_view.parse_owner(owner), datetime.now(UTC)
        )  # fmt: skip
        toast = await _owner_toast(request, project, change)
    except HubError as e:
        error, status = f"Nothing changed: {_why(e)}", e.status_code
    if not panel:
        return await _body(request, ctx, status=status, error=error, toast=toast)
    build = _ask_of(f"assign:{project}") if panel == "ask" else _project_of(project, panel)
    if panel == "ask" and not error:  # it is no longer an "Assign": the project takes its place
        build = _project_of(project, "tasks")
    page = await _panel(
        request, ctx, build, status=status, with_body=True, error=error, toast=toast
    )  # fmt: skip
    return _retarget(page) if error else page


async def _domain_of(db: Database, project: str) -> str | None:
    row = await db.fetchone("SELECT domain_id FROM project_info WHERE goal_id=?", (project,))
    return row["domain_id"] if row else None


@router.post("/home-next/domain", response_class=HTMLResponse)
async def domain(
    request: Request,
    project: str = Form(max_length=ID),
    domain: str = Form(default="", max_length=ID),
    panel: str = Form(default="tasks", max_length=20),
    ctx: AuthContext = Depends(_him),
) -> HTMLResponse:
    db = get_db(request)
    build = _project_of(project, panel)
    was = await _domain_of(db, project)
    try:
        change = await projects.set_domain(db, request.app.state, ctx, project, domain or None)
    except HubError as e:
        return _retarget(
            await _panel(request, ctx, build, status=e.status_code, error=f"Nothing changed: {_why(e)}")
        )  # fmt: skip
    now_under = await learning.follow(db, ctx, project, was, datetime.now(UTC)) if change else ""
    text = (
        f"Saved. Messages like this go under {clean(now_under, 130)} from now on."
        if now_under
        else "Saved."
    )
    return await _panel(
        request, ctx, build, with_body=True, toast={"text": text, "change": change}
    )  # fmt: skip


@router.post("/home-next/bring-back", response_class=HTMLResponse)
async def bring_back(
    request: Request, result: str = Form(max_length=ID), ctx: AuthContext = Depends(_him)
) -> HTMLResponse:
    """A message the sorter skipped is one for him to decide after all."""
    sorting = request.app.state.board.sorting
    try:
        await sorting.bring_back(ctx, result, datetime.now(UTC))
    except HubError as e:
        return await _body(
            request, ctx, status=e.status_code, error=f"Nothing changed: {_why(e)}"
        )  # fmt: skip
    if await sorting.mode() == "on":
        return await _body(request, ctx, sent="Brought back. It’s under Needs you.")
    return await _body(
        request, ctx, sent="Marked as wrong. Sorting is on trial, so nothing was made of it."
    )  # fmt: skip


@router.post("/home-next/done-project", response_class=HTMLResponse)
async def done_project(
    request: Request,
    project: str = Form(max_length=ID),
    to: Literal["done", "open"] = Form(),
    ctx: AuthContext = Depends(_him),
) -> HTMLResponse:
    try:
        change = await projects.set_done(
            get_db(request), request.app.state, ctx, project, done=to == "done"
        )
    except HubError as e:
        return _retarget(
            await _panel(
                request,
                ctx,
                _project_of(project, "tasks"),
                status=e.status_code,
                error=f"Nothing changed: {_why(e)}",
            )  # fmt: skip
        )
    text = "Marked as done." if to == "done" else "Reopened."
    return await _body(request, ctx, toast={"text": text, "change": change})


@router.post("/home-next/delete", response_class=HTMLResponse)
async def delete(
    request: Request, project: str = Form(max_length=ID), ctx: AuthContext = Depends(_him)
) -> HTMLResponse:
    try:
        change = await projects.delete(get_db(request), request.app.state, ctx, project)
    except HubError as e:
        return _retarget(
            await _panel(
                request,
                ctx,
                _project_of(project, "tasks"),
                status=e.status_code,
                error=f"Nothing changed: {_why(e)}",
            )  # fmt: skip
        )
    return await _body(request, ctx, toast={"text": "Deleted.", "change": change})


@router.post("/home-next/undo", response_class=HTMLResponse)
async def undo(
    request: Request, change: str = Form(max_length=ID), ctx: AuthContext = Depends(_him)
) -> HTMLResponse:
    db = get_db(request)
    try:
        row = await db.fetchone("SELECT goal_id FROM project_changes WHERE id=?", (change,))
        was = await _domain_of(db, row["goal_id"]) if row else None
        project = await projects.undo(db, request.app.state, ctx, change)
        await learning.follow(db, ctx, project, was, datetime.now(UTC))
    except HubError as e:
        return await _body(request, ctx, status=e.status_code, error=f"Not undone: {_why(e)}")
    return await _body(request, ctx, sent="Undone.")


@router.post("/home-next/task", response_class=HTMLResponse)
async def add_task(
    request: Request,
    project: str = Form(max_length=ID),
    title: str = Form(default="", max_length=TEXT),
    ctx: AuthContext = Depends(_him),
) -> HTMLResponse:
    build = _project_of(project, "tasks")
    try:
        await projects.add_task(get_db(request), request.app.state, ctx, project, title)
    except HubError as e:
        return _retarget(
            await _panel(
                request,
                ctx,
                build,
                status=e.status_code,
                error=f"Not added: {_why(e)}",
                typed=title,
            )  # fmt: skip
        )
    return await _panel(request, ctx, build, with_body=True)


@router.post("/home-next/message", response_class=HTMLResponse)
async def message(
    request: Request,
    project: str = Form(max_length=ID),
    text: str = Form(default="", max_length=TEXT),
    ctx: AuthContext = Depends(_him),
) -> HTMLResponse:
    build = _project_of(project, "messages")
    try:
        await projects.message(get_db(request), request.app.state, ctx, project, text)
    except HubError as e:
        return _retarget(
            await _panel(
                request, ctx, build, status=e.status_code, error=f"Not sent: {_why(e)}", typed=text
            )  # fmt: skip
        )
    return await _panel(request, ctx, build, said="Sent.")


@router.post("/home-next/project/new", response_class=HTMLResponse)
async def create(
    request: Request,
    name: str = Form(default="", max_length=TEXT),
    domain: str = Form(default="", max_length=ID),
    owner: str = Form(default="", max_length=KEY),
    due: str = Form(default="", max_length=10),
    done_when: str = Form(default="", max_length=TEXT),
    ctx: AuthContext = Depends(_him),
) -> HTMLResponse:
    typed = {"name": name, "domain": domain, "owner": owner, "due": due, "done_when": done_when}
    words = name.strip()
    title = " ".join(words.splitlines()[0].split()) if words else ""
    if len(title) > 120:
        title = title[:119].rstrip() + "…"
    try:
        chosen = None
        if owner:
            who = owners_view.parse_owner(owner)
            if who is None:
                raise HubError(422, "no such owner")
            chosen = (who,)
        pid = await projects.create(
            get_db(request), request.app.state, ctx, name=title, domain_id=domain or None, owners=chosen,
            due=due or None, done_when=done_when.strip(), details=words if words != title else "",
        )  # fmt: skip
    except HubError as e:
        return _retarget(
            await _panel(
                request, ctx, _new_of(typed), status=e.status_code, error=f"Not started: {_why(e)}"
            )  # fmt: skip
        )
    who = await _names(request, pid)
    said = f"Started. {clean(who, 120)} {'have' if ' and ' in who else 'has'} it." if who else "Started. Pick an owner at the top."  # fmt: skip
    return await _body(request, ctx, toast={"text": said, "change": ""})
