"""WORK-PROJECTS W2: the "New task" drawer and its two posts (owner cookie + CSRF, PRIVATE app only).

Its router stands before teams_router's: /work/tasks/new would else be read as a task id."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from starlette.datastructures import FormData, UploadFile

from hub.auth.deps import AuthContext, get_db
from hub.console.compress import Compressed
from hub.console.teams_router import ID, _err, source
from hub.dashboard import auth
from hub.dashboard.router import SECURITY_HEADERS, render
from hub.db.conn import Database
from hub.messages import attachments
from hub.news import items as news_items
from hub.rooms.errors import HubError
from hub.teams import blockers, directives, pipeline, project_tasks

NONE = "none"  # "No project", chosen; an empty value is a project not chosen yet

router = APIRouter(
    prefix="/dashboard", tags=["teams"], include_in_schema=False, route_class=Compressed
)


async def _doing(db: Database, agent_id: str) -> str:
    r = await db.fetchone(
        "SELECT title FROM tasks WHERE assignee_id=? AND state='working' ORDER BY updated_at DESC LIMIT 1",
        (agent_id,),
    )
    return str(r["title"])[:80] if r else ""


async def _goes(request: Request, ctx: AuthContext, project_id: str) -> dict[str, Any]:
    """Who is on the chosen project, what each does now, and who could be given the task."""
    db = get_db(request)
    everyone = (await source(request, ctx).assignable())["agents"]
    out: dict[str, Any] = {
        "project": None,
        "team": None,
        "owners": [],
        "on": [],
        "others": [],
        "teams": [],
        "first": "",
        "chosen": bool(project_id),
        "names": {},
    }
    goal = None
    if project_id and project_id != NONE:
        try:
            goal = await project_tasks._project(db, ctx, project_id)  # noqa: SLF001
        except HubError as e:
            out["gone"] = str(e.detail)
    if goal is not None:
        out["project"] = goal["id"]
        team_id, owners = await project_tasks._owners(db, goal)  # noqa: SLF001
        ids = owners
        if team_id:
            team = await db.fetchone("SELECT * FROM teams WHERE id=?", (team_id,))
            assert team is not None  # _owners only names a team that is there
            out["team"] = {"id": team["id"], "name": team["name"], "lead": team["lead_agent_id"]}
            rows = await db.fetchall(
                "SELECT agent_id FROM team_members WHERE team_id=? AND removed_at IS NULL ORDER BY position, agent_id",
                (team_id,),
            )
            ids = [r["agent_id"] for r in rows]
        out["owners"] = owners
        out["first"] = team["lead_agent_id"] if team_id else (owners[0] if owners else "")
        out["on"] = [{"id": a, "doing": await _doing(db, a)} for a in ids[:40]]
        if not ids:
            out["teams"] = [
                dict(r)
                for r in await db.fetchall(
                    "SELECT id, name FROM teams WHERE status!='archived' ORDER BY name"
                )
            ]
    on = {m["id"] for m in out["on"]}
    out["others"] = [a["id"] for a in everyone if a["id"] not in on]
    out["names"] = {a["id"]: a["name"] for a in everyone}  # `name (id)`
    return out


async def _projects(request: Request, ctx: AuthContext) -> list[dict[str, Any]]:
    got = await directives.list_directives(get_db(request), ctx, status="active", limit=200)
    return [{"id": d["id"], "title": d["title"]} for d in got["directives"]]


@router.get("/work/tasks/new", response_class=HTMLResponse)
async def new_task(
    request: Request,
    project: str = "",
    more: str = "",
    news: str = "",
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    project = project if ID.match(project) else ""
    story = await news_items.story(get_db(request), news) if ID.match(news) else None
    return render(
        request,
        "console/teams/_new_task.html",
        projects=await _projects(request, ctx),
        more=more == "1",
        story=story,
        cards=await _open_cards(get_db(request)),
        g=await _goes(request, ctx, project),
    )


@router.get("/work/tasks/new/goes", response_class=HTMLResponse)
async def new_task_goes(
    request: Request, project: str = "", ctx: AuthContext = Depends(auth.owner)
) -> HTMLResponse:
    """Only the part that depends on the project, so what was typed stays as it is."""
    project = project if ID.match(project) else ""
    return render(
        request, "console/teams/_new_task_goes.html", g=await _goes(request, ctx, project)
    )


async def _open_cards(db: Any) -> list[dict[str, str]]:
    """Team cards something can start after: not finished, newest first. The id's end tells two of one title apart."""
    rows = await db.fetchall(
        "SELECT message_id, title FROM tasks WHERE team_id IS NOT NULL AND title IS NOT NULL"
        " AND state NOT IN ('completed','failed','canceled') ORDER BY updated_at DESC LIMIT 200"
    )
    return [
        {"id": r["message_id"], "pick": f"{r['title'][:80]} · {r['message_id'][-6:]}"} for r in rows
    ]


async def _named_card(db: Any, typed: str) -> str | None:
    """A pick from the list, a whole card id, or the exact title of one open card."""
    cards = await _open_cards(db)
    hits = [c["id"] for c in cards if typed in (c["pick"], c["id"])]
    hits = hits or [
        c["id"] for c in cards if c["pick"].rsplit(" · ", 1)[0].casefold() == typed.casefold()
    ]
    return hits[0] if len(hits) == 1 else None


# the fields of the form, each with the most it may hold
FIELDS = {
    "project": 64, "title": 300, "details": 4000, "done_when": 300, "assignee": 64, "owner": 72, "priority": 8, "due": 10,
    "start": 12, "reviewer": 64, "after": 300, "after_live": 1, "news": 64,
}  # fmt: skip
MAX_REQUEST = attachments.MAX_PER_MESSAGE * attachments.MAX_FILE + attachments.FRAMING


def _files(form: FormData) -> list[UploadFile]:
    """The files chosen; a browser sends one nameless empty part when none was. Refused here, before the task is added."""
    out = [f for f in form.getlist("files") if isinstance(f, UploadFile) and f.filename]
    if len(out) > attachments.MAX_PER_MESSAGE:
        raise HubError(422, f"at most {attachments.MAX_PER_MESSAGE} files")
    for f in out:
        if not f.size:
            raise HubError(422, f"{attachments.clean_name(f.filename)} is empty")
        if f.size > attachments.MAX_FILE:
            raise HubError(413, f"{attachments.clean_name(f.filename)} is over 25 MB")
    return out


@router.post("/work/tasks")
async def create_task(request: Request, ctx: AuthContext = Depends(auth.owner)) -> Response:
    """The form is read here, not by FastAPI: the size of a request with files is checked before any of it is read."""
    auth.check_csrf(request)
    length = request.headers.get("content-length", "")
    if not length.isdigit():
        return _err("Content-Length is required.", 411)
    if int(length) > MAX_REQUEST:
        return _err("The files are too large together.", 413)
    async with request.form(max_files=attachments.MAX_PER_MESSAGE + 1, max_fields=20) as form:
        # a multipart form sends each line break as CRLF: one character in the box, so one here
        sent = {k: str(form.get(k) or "").replace("\r\n", "\n") for k in FIELDS}
        if long := next((k for k, v in sent.items() if len(v) > FIELDS[k]), None):
            return _err(f"{long.replace('_', ' ')} is too long")
        try:
            files = _files(form)
        except HubError as e:
            return _err(str(e.detail), e.status_code)
        return await _create(request, ctx, files, **sent)


async def _create(
    request: Request,
    ctx: AuthContext,
    files: list[UploadFile],
    *,
    project: str,
    title: str,
    details: str,
    done_when: str,
    assignee: str,
    owner: str,
    priority: str,
    due: str,
    start: str,
    reviewer: str,
    after: str,
    after_live: str,
    news: str,
) -> Response:
    db, state = get_db(request), request.app.state
    project = project.strip()
    if not project:
        return _err("choose a project, or No project")
    project = "" if project == NONE else project
    if project and not ID.match(project):
        return _err("that project is not there any more", 404)
    if not title.strip():
        return _err("say what needs doing")
    title, details = project_tasks.shorten(title, details)
    also = None
    if news:  # a story from the News drawer: its headline and link go with the task, marked as outside words
        story = await news_items.story(db, news) if ID.match(news) else None
        if story is None:
            return _err("that story is no longer there", 404)
        details = "\n\n".join(x for x in (details.strip(), news_items.words(story)) if x)
        also = news_items.became_task(story, ctx.agent_id, datetime.now(UTC))
    owned = False
    try:
        waits = None
        if after.strip():  # looked up before anything is written: a mistyped title changes nothing
            found = await _named_card(db, after.strip())
            if found is None:
                return _err("Starts after: no open task of that title; pick one from the list")
            waits = f"live:{found}" if after_live else found
            if owner.startswith("agent:"):
                return _err("only a team's task can start after another task: pick a team")
            await blockers.check_after(db, ctx, waits)
        if owner and project:  # "Nobody owns this project yet": he picks, then the task goes there
            kind, _, who = owner.partition(":")
            if kind not in ("team", "agent") or not ID.match(who):
                return _err("pick who owns the project")
            await project_tasks._project(db, ctx, project)  # noqa: SLF001
            assign = {"team_id": who} if kind == "team" else {"agent_ids": [who]}
            await directives.assign_directive(db, state, ctx, project, assign)
            owned = True
        out = await project_tasks.add_project_task(
            db,
            state,
            ctx,
            project or None,
            title,
            details,
            assignee=assignee or None,
            priority=priority or None,
            due_at=due or None,
            done_when=done_when,
            reviewer=reviewer or None,
            after=waits,
            also=also,
            attach=attachments.uploads(db, request.app.state.settings, ctx, files)
            if files
            else None,
        )
    except HubError as e:
        said = (
            f"{e.detail} (The project has its new owner; the task was not added.)"
            if owned
            else str(e.detail)
        )
        return _err(said, e.status_code)
    note = out["note"]
    if waits:
        note += f" It starts by itself when that task is {'live' if after_live else 'done'}."
    elif (
        start == "in_progress"
    ):  # the task is there whatever this says: never an error from here on
        if out["team_id"] and out["assignee_id"]:
            try:
                await pipeline.move_task(db, state, ctx, out["id"], "in_progress")
            except HubError as e:
                note += f" Not started: {e.detail}"
        else:
            note += " It starts when whoever has it takes it."
    where = "Added."
    if project:
        r = await db.fetchone("SELECT title FROM goals WHERE id=?", (project,))
        where = f"Added to {str(r['title'])[:80]}." if r else where
    return JSONResponse(
        {"ok": True, "id": out["id"], "said": f"{where} {note}".strip()}, headers=SECURITY_HEADERS
    )


@router.post("/work/tasks/{task_id}/undo")
async def undo_task(
    task_id: str, request: Request, ctx: AuthContext = Depends(auth.owner)
) -> Response:
    auth.check_csrf(request)
    if not ID.match(task_id):
        return _err("task not found", 404)
    try:
        await project_tasks.undo_add(get_db(request), request.app.state, ctx, task_id)
    except HubError as e:
        return _err(str(e.detail), e.status_code)
    return JSONResponse({"ok": True}, headers=SECURITY_HEADERS)
