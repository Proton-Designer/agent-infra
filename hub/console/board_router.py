"""The Board page (Brain + Board): Ayman's own console session only. PRIVATE app; the public host passes it on behind the PIN, like
every console page (hub/public/app.py).

As on the Rules page a press answers 200 with the page body again, and what came of it, a refusal too, stands in the section where
he pressed. Switching something on and forgetting take two steps: the second needs the token the first one minted for exactly what
it showed (hub/console/confirm.py). This is the only screen where his yes or no to an agent's question (hub/trust taps) is given.

Every press is audited with ids and counts, never with words. Search is a POST, so what he looks for is in no access log."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal, cast
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from hub.auth.deps import AuthContext, get_db
from hub.auth.limiter import client_ip
from hub.board import Board
from hub.console import board_view as view
from hub.console import confirm, service
from hub.console import rules as rules_view
from hub.console.compress import Compressed
from hub.console.text import clean
from hub.console.waiting import waiting
from hub.dashboard import auth
from hub.dashboard.router import _owner_or_redirect, render
from hub.db.audit import audit
from hub.domains.mode import board_mode
from hub.facts import service as facts
from hub.owners.service import short
from hub.rooms.errors import HubError
from hub.trust import service as trust

router = APIRouter(
    prefix="/dashboard", tags=["console"], include_in_schema=False, route_class=Compressed
)
ID, WORD, TEXT = 64, 200, 20_000  # what a form may send; what it may say is checked where it counts


async def _only_him(request: Request, ctx: AuthContext) -> None:
    """The console also lets an agent with the owner tier in. This page does not: it holds his yes and what is his alone."""
    if not trust.is_owner(ctx):
        async with get_db(request).write() as c:
            await audit(c, ctx.agent_id, "board.deny", None, {"ip": client_ip(request)}, ok=False)
        raise HTTPException(403, detail={"code": "forbidden", "message": "only Ayman's session"})


async def _him(request: Request, ctx: AuthContext = Depends(auth.owner)) -> AuthContext:
    """A press: him, from this page."""
    await _only_him(request, ctx)
    auth.check_csrf(request)
    return ctx


def _board(request: Request) -> Board:
    return request.app.state.board


def _now() -> datetime:
    return datetime.now(UTC)


async def _body(request: Request, **more: Any) -> HTMLResponse:
    query = more.pop("query", "")
    if (
        request.headers.get("hx-target") == "hx-root"
    ):  # pressed in a panel of Home: Home is drawn again
        from hub.console import home_next_router  # it imports this module's view

        return await home_next_router.pressed(request, more["said"])
    data = await view.page(_board(request), _now(), query)
    six = await board_mode(get_db(request), request.app.state.settings.board) == "on"
    return render(request, "console/_board_home.html", six=six, **data, **more)


async def _noted(
    request: Request, ctx: AuthContext, what: str, target: str | None, ok: bool, **detail: Any
) -> None:
    async with get_db(request).write() as c:
        await audit(
            c, ctx.agent_id, f"board.{what}", target, {**detail, "ip": client_ip(request)}, ok
        )


async def _act(
    request: Request,
    ctx: AuthContext,
    at: str,
    what: str,
    target: str | None,
    do: Callable[[], Awaitable[str]],
    typed: dict[str, str] | None = None,
    top: bool = False,  # said beside the button in the summary bar, not where the parts are
    show: Callable[..., Awaitable[HTMLResponse]] | None = None,  # the page that says it (Settings)
    **detail: Any,
) -> HTMLResponse:
    """Do it, write down that it was tried, and show the page with what came of it at `at`."""
    ok = True
    try:
        text = await do()
    except HubError as e:
        ok = False
        why: Any = e.detail
        text = str(why["message"] if isinstance(why, dict) else why)
        if e.status_code == 404 and text in ("not found", "no such tap"):
            text = "it is no longer there"
    except (LookupError, sqlite3.IntegrityError):  # purged or merged since the page was drawn
        ok, text = False, "it is no longer there"
    await _noted(request, ctx, what, target, ok, **detail)
    said = {
        "at": at,
        "bad": not ok,
        "text": text if ok else f"Nothing changed: {text}.",
        "top": top,
    }
    return await (show or _body)(request, said=said, typed=(typed or {}) if not ok else {})


# ---- the page
@router.get("/board", response_class=HTMLResponse)
async def board_page(request: Request) -> Response:
    """Off and shadow: the page. On: what needs him is on Home, the rest is at /board/about."""
    if await board_mode(get_db(request), request.app.state.settings.board) != "on":
        return await _page(request)
    got = await _owner_or_redirect(request)
    return got if isinstance(got, Response) else RedirectResponse("/dashboard", status_code=303)


@router.get("/board/about", response_class=HTMLResponse)
async def about_page(request: Request) -> Response:
    """ "About you": what agents know, the setup lists, Advanced. Before the switch it is all on the Board page."""
    if await board_mode(get_db(request), request.app.state.settings.board) != "on":
        return RedirectResponse("/dashboard/board", status_code=303)
    return await _page(request)


async def _page(request: Request) -> Response:
    got = await _owner_or_redirect(request)
    if isinstance(got, Response):
        return got
    await _only_him(request, got)
    db = get_db(request)
    async with db.write() as c:
        await audit(c, got.agent_id, "dashboard.view", "board", {"ip": client_ip(request)})
    bar = await service.status_bar(db, request.app.state, got.agent_id)
    data = await view.page(_board(request), _now())
    if bar["menu_six"]:  # "needs your answer" is Home's own number, not the Board's questions alone
        n = (await waiting(db, request.app.state, got.agent_id, _now())).count
        data["summary"]["needs"] = f"{n} need{'s' if n == 1 else ''} your answer." if n else "Nothing needs you."  # fmt: skip
    return render(
        request,
        "console/board.html",
        six=bar["menu_six"],
        **data,
        bar=bar,
        paused=bar["paused"],
        mode_rows=await rules_view.pill_rows(request, db),
        active="board",
    )


# ---- two steps
async def _confirmed(
    request: Request,
    ctx: AuthContext,
    action: str,
    subject: str,
    ask: dict[str, Any],
    ct: str,
    show: Callable[..., Awaitable[HTMLResponse]] | None = None,
) -> HTMLResponse | None:
    """None = he has pressed yes on exactly this question. Otherwise the answer: the question, or that it was already done."""
    got = confirm.verdict(ct, action, subject, ctx.agent_id) if ct else "none"
    if got == "ok":
        return None
    if ct:
        await confirm.denied(get_db(request), request, ctx.agent_id, action, "board", got)
    show = show or _body
    if got == "used":
        return await show(
            request, said={"at": ask["at"], "bad": True, "text": "That was already done."}
        )
    ask["fields"] = [*ask["fields"], ("ct", confirm.mint(action, subject, ctx.agent_id))]
    said = None
    if ct:
        said = {"at": ask["at"], "bad": True, "text": "Nothing changed: that question ran out or its answer changed. Look again."}  # fmt: skip
    return await show(request, ask=ask, said=said)


@router.post("/board-do/mode", response_class=HTMLResponse)
async def set_mode(
    request: Request,
    part: str = Form(default="", max_length=ID),
    to: str = Form(default="", max_length=ID),
    ct: str = Form(default="", max_length=WORD),
    ctx: AuthContext = Depends(_him),
) -> HTMLResponse:
    return await switch(request, ctx, part, to, ct)


async def switch(
    request: Request,
    ctx: AuthContext,
    part: str,
    to: str,
    ct: str,
    *,
    show: Callable[..., Awaitable[HTMLResponse]] | None = None,
    action: str = "/dashboard/board-do/mode",
) -> HTMLResponse:
    """A part of the board (off, shadow, on) or a switch (off, on)."""
    p, modes, at = view.PARTS.get(part), trust.MODES, "status"
    if p is None:
        p, modes, at = view.SWITCHES.get(part), ("off", "on"), "switches"
    if p is None or to not in modes:
        raise HTTPException(400, detail={"code": "bad_mode", "message": "no such part or mode"})
    if to == "on":
        ask = {
            "at": at, "what": f"Switch on: {p.name}?", "lines": [p.on], "button": "Switch on",
            "action": action, "fields": [("part", part), ("to", to)],
        }  # fmt: skip
        page = await _confirmed(request, ctx, "board-on", part, ask, ct, show)
        if page is not None:
            await _noted(request, ctx, "mode_ask", p.key, True, to=to)
            return page

    async def do() -> str:
        await view.set_state(get_db(request), ctx, p.key, to, "board.state", _now(), to=to)
        return f"{p.name}: {view.MODE_WORDS[to]}."

    return await _act(request, ctx, at, "mode", p.key, do, show=show, to=to)


@router.post("/board-do/alerts", response_class=HTMLResponse)
async def alerts(
    request: Request,
    to: Literal["stop", "resume"] = Form(),
    ctx: AuthContext = Depends(_him),
) -> HTMLResponse:
    async def do() -> str:
        return await _board(request).reply(f"{to} alerts", _now()) or ""

    return await _act(request, ctx, "status", "alerts", None, do, top=True, to=to)


@router.post("/board-do/tap", response_class=HTMLResponse)
async def tap(
    request: Request,
    tap_id: str = Form(max_length=ID),
    answer: Literal["yes", "no"] = Form(),
    ctx: AuthContext = Depends(_him),
) -> HTMLResponse:
    async def do() -> str:
        await trust.answer_tap(get_db(request), ctx, tap_id, answer == "yes", _now())
        return (
            "You said yes. It counts once, for exactly this." if answer == "yes" else "You said no."
        )

    return await _act(request, ctx, "taps", "tap", tap_id, do)


# ---- facts
_ANSWERED = {
    "saved": "Saved.",
    "confirmed": "Saved. It was already known.",
    "history": "Saved as something that was true before.",
    "scheduled": "Saved. It counts from its start day.",
    "asked": "Not saved yet: there is one more question for you.",
}


def answered(out: facts.Outcome) -> str:
    """What came of his answer, said to him: the rules' own reasons are for the logs."""
    if out.result == "ignored" and out.why == "it has ended":
        return "Noted: it has ended."
    return _ANSWERED.get(out.result, "Noted. Nothing was changed.")


async def _facts_on(request: Request) -> None:
    b = _board(request)
    if await facts.mode(b.db, b.facts) != "on":
        raise HubError(409, "facts are not on, so nothing is saved or taken back")


@router.post("/board-do/answer", response_class=HTMLResponse)
async def answer(
    request: Request,
    question_id: str = Form(max_length=ID),
    answer: str = Form(default="", max_length=WORD),
    typed: str = Form(default="", max_length=TEXT),
    ctx: AuthContext = Depends(_him),
) -> HTMLResponse:
    async def do() -> str:
        await _facts_on(request)
        said = (answer or typed).strip()
        if not said:
            raise HubError(422, "write an answer first")
        b = _board(request)
        out = await facts.answer(b.db, ctx, question_id, said, _now(), b.facts.tz)
        return answered(out)

    return await _act(
        request, ctx, "questions", "answer", question_id, do, {f"q-{question_id}": typed}
    )


@router.post("/board-do/undo", response_class=HTMLResponse)
async def undo(
    request: Request, change_id: str = Form(max_length=ID), ctx: AuthContext = Depends(_him)
) -> HTMLResponse:
    async def do() -> str:
        await _facts_on(request)
        b = _board(request)
        await facts.undo(b.db, ctx, change_id, _now(), b.facts.tz)
        return "Undone."

    return await _act(request, ctx, "changes", "undo", change_id, do)


@router.post("/board-do/fact", response_class=HTMLResponse)
async def fact(
    request: Request,
    subject: str = Form(max_length=TEXT),
    attribute: str = Form(pattern=r"^[a-z][a-z0-9_]{0,39}$"),
    to: Literal["change", "remove"] = Form(),
    value: str = Form(default="", max_length=TEXT),
    at: str = Form(default="facts", max_length=WORD),
    until: str = Form(default="", max_length=10),
    had_until: str = Form(default="", max_length=10),
    ctx: AuthContext = Depends(_him),
) -> HTMLResponse:
    """NIGHT item 26: one thing agents know, changed or removed where it stands. Both can be undone under "Saved lately"."""

    async def do() -> str:
        await _facts_on(request)
        b = _board(request)
        if to == "remove":
            await facts.end(b.db, ctx, subject, attribute, _now(), b.facts.tz)
            return "Removed. Undo it under Saved lately."
        said = " ".join(value.split())
        if not said:
            raise HubError(422, "say what it is now")
        category = facts.OF_HIM.get(attribute) or await view.category_of(b.db, subject, attribute)
        ends = None
        if until:  # the last day he is away: it ends at the midnight after it
            try:
                day = date.fromisoformat(until) + timedelta(days=1)
            except ValueError:
                raise HubError(422, "that is not a date") from None
            ends = datetime(day.year, day.month, day.day, tzinfo=ZoneInfo(b.facts.tz))
            if ends <= _now():
                raise HubError(422, "that day has passed")
        elif had_until:  # he cleared the date: a save alone would keep the old end
            await facts.end(b.db, ctx, subject, attribute, _now(), b.facts.tz)
        out = await facts.remember(
            b.db, ctx, facts.Remember(subject, attribute, said, category, origin="his_words", quote=said, valid_to=ends), _now(), b.facts
        )  # fmt: skip
        if out.result not in ("saved", "confirmed", "scheduled"):
            raise HubError(409, out.why or "it was not saved")
        return "Saved."

    where = "facts" if to == "remove" else at
    return await _act(request, ctx, where, "fact", attribute, do)


@router.post("/board-do/find", response_class=HTMLResponse)
async def find(
    request: Request,
    q: str = Form(default="", max_length=TEXT),
    ctx: AuthContext = Depends(_him),
) -> HTMLResponse:
    await _noted(request, ctx, "find", None, True)
    return await _body(request, query=" ".join(q.split())[: facts.MAX_NAME])


@router.post("/board-do/forget", response_class=HTMLResponse)
async def forget(
    request: Request,
    phrase: str = Form(default="", max_length=TEXT),
    ct: str = Form(default="", max_length=WORD),
    ctx: AuthContext = Depends(_him),
) -> HTMLResponse:
    return await forget_name(request, ctx, phrase, ct)


async def forget_name(
    request: Request,
    ctx: AuthContext,
    phrase: str,
    ct: str,
    *,
    show: Callable[..., Awaitable[HTMLResponse]] | None = None,
    action: str = "/dashboard/board-do/forget",
) -> HTMLResponse:
    b, phrase, typed = _board(request), " ".join(phrase.split()), {"forget": phrase}
    lines: list[str] = []

    async def look() -> str:
        if not phrase or len(phrase) > facts.MAX_NAME:
            raise HubError(422, f"write a name of 1 to {facts.MAX_NAME} characters")
        lines.extend(await view.would_forget(b, ctx, phrase, _now()))
        return ""

    try:
        await look()
    except HubError:
        return await _act(request, ctx, "forget", "forget", None, look, typed, show=show)
    # bound to what he is shown: if more would go by now, he is asked again
    subject = hashlib.sha256(json.dumps([phrase, lines]).encode()).hexdigest()
    ask = {
        "at": "forget", "what": f"Forget “{clean(phrase, facts.MAX_NAME)}” for good?",
        "lines": [*lines, "This cannot be undone."], "button": "Forget it", "danger": True,
        "action": action, "fields": [("phrase", phrase)],
    }  # fmt: skip
    page = await _confirmed(request, ctx, "board-forget", subject, ask, ct, show)
    if page is not None:
        await _noted(request, ctx, "forget_ask", None, True)
        return page

    async def do() -> str:
        counts = await facts.forget(b.db, ctx, phrase, _now(), b.facts.tz)
        gone = sum(n for k, n in counts.items() if k != "names_left")
        return f"Forgotten: {gone} entries are gone."

    return await _act(request, ctx, "forget", "forget", None, do, typed, show=show)


# ---- items
@router.post("/board-do/item", response_class=HTMLResponse)
async def item(
    request: Request,
    item_id: str = Form(max_length=ID),
    press: Literal["got_it", "duplicate", "wrong", "done"] = Form(),
    ctx: AuthContext = Depends(_him),
) -> HTMLResponse:
    b = _board(request)

    async def do() -> str:
        row = await b.db.fetchone(  # merged into another one since the page was drawn: that one is meant
            "SELECT i.id, i.state FROM items i WHERE i.id=? OR i.id=(SELECT item_id FROM item_changes"
            " WHERE json_extract(what,'$.merged')=?) LIMIT 1",
            (item_id, item_id),
        )
        if row is None:
            raise LookupError(item_id)
        number = short(row["id"])
        if press == "done":
            await b.owners.owner_acted(row["id"], _now())
            return f"{number} is closed. Nothing more is said about it."
        if row["state"] in ("closed", "cancelled"):
            raise HubError(409, f"{number} is already {row['state']}")
        await b.sender.ack(row["id"], cast(Any, press), _now())
        return f"Noted for {number}. It is not said again."

    return await _act(request, ctx, "items", "item", item_id, do, press=press)


# ---- lists
@router.post("/board-do/list", response_class=HTMLResponse)
async def save_list(
    request: Request,
    name: Literal["critical", "named", "words"] = Form(),
    entries: list[str] = Form(default=[]),
    add: str = Form(default="", max_length=TEXT),
    ctx: AuthContext = Depends(_him),
) -> HTMLResponse:
    # one field of lines (the text box), or one field per entry and the new one
    text = "\n".join([*entries, *([add] if add.strip() else [])])
    if len(text) > TEXT:
        return HTMLResponse("too long", 422)

    async def do() -> str:
        kept = await view.save_list(get_db(request), ctx, name, text, _now())
        return f"Saved, {len(kept)} on the list."

    return await _act(
        request, ctx, f"list-{name}", "list", name, do, {name: text, f"add-{name}": add}
    )


@router.post("/board-do/speakers", response_class=HTMLResponse)
async def speakers(
    request: Request,
    ids: list[str] = Form(default=[]),
    ctx: AuthContext = Depends(_him),
) -> HTMLResponse:
    async def do() -> str:
        b = _board(request)
        await facts.set_speakers(b.db, ctx, ids, _now(), b.facts.tz)
        return f"Saved, {len(set(ids))} may pass on your words."

    return await _act(request, ctx, "speakers", "speakers", None, do)


@router.post("/board-do/routes", response_class=HTMLResponse)
async def routes(
    request: Request,
    area: str = Form(default="", max_length=ID),
    lines: str = Form(default="", max_length=TEXT),
    ctx: AuthContext = Depends(_him),
) -> HTMLResponse:
    async def do() -> str:
        wanted = view.parse_routes(lines)
        await _board(request).owners.set_routes(ctx, area.strip(), wanted)
        return f"Saved, {len(wanted)} on the list." if wanted else "Saved, the list is empty."

    return await _act(request, ctx, "routes", "routes", None, do, {f"r-{area}": lines, "area": area})  # fmt: skip


@router.post("/board-do/subject", response_class=HTMLResponse)
async def subject(
    request: Request,
    name: str = Form(default="", max_length=TEXT),
    kind: str = Form(default="", max_length=ID),
    also: str = Form(default="", max_length=TEXT),
    ctx: AuthContext = Depends(_him),
) -> HTMLResponse:
    async def do() -> str:
        if kind not in facts.SUBJECT_KINDS:
            raise HubError(422, "choose what it is")
        b, nicks = _board(request), [n for n in also.split(",") if n.strip()]
        got = await facts.add_subject(b.db, ctx, name, kind, nicks, _now(), b.facts.tz)
        return f"Saved: {clean(got['name'], facts.MAX_NAME)}."

    return await _act(request, ctx, "subjects", "subject", None, do, {"name": name, "also": also})
