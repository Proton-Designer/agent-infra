"""WORK-PROJECTS W2: the "New task" drawer and its two posts (owner cookie + CSRF, PRIVATE app only).

Its router stands before teams_router's: /work/tasks/new would else be read as a task id."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

from hub.agents.label import plain
from hub.auth.deps import AuthContext, get_db
from hub.console.compress import Compressed
from hub.console.teams_router import ID, _err, source
from hub.dashboard import auth
from hub.dashboard.router import SECURITY_HEADERS, render
from hub.db.conn import Database
from hub.rooms.errors import HubError
from hub.teams import directives, pipeline, project_tasks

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
    out["names"] = {
        r["id"]: plain(r["display_name"]) or r["id"]
        for r in await db.fetchall("SELECT id, display_name FROM agents")
    }
    return out


async def _projects(request: Request, ctx: AuthContext) -> list[dict[str, Any]]:
    got = await directives.list_directives(get_db(request), ctx, status="active", limit=200)
    return [{"id": d["id"], "title": d["title"]} for d in got["directives"]]


@router.get("/work/tasks/new", response_class=HTMLResponse)
async def new_task(
    request: Request,
    project: str = "",
    more: str = "",
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    project = project if ID.match(project) else ""
    return render(
        request,
        "console/teams/_new_task.html",
        projects=await _projects(request, ctx),
        more=more == "1",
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


@router.post("/work/tasks")
async def create_task(
    request: Request,
    project: str = Form("", max_length=64),
    title: str = Form("", max_length=300),
    details: str = Form("", max_length=4000),
    done_when: str = Form("", max_length=300),
    assignee: str = Form("", max_length=64),
    owner: str = Form("", max_length=72),
    priority: str = Form("", max_length=8),
    due: str = Form("", max_length=10),
    start: str = Form("", max_length=12),
    reviewer: str = Form("", max_length=64),
    ctx: AuthContext = Depends(auth.owner),
) -> Response:
    auth.check_csrf(request)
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
    owned = False
    try:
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
        )
    except HubError as e:
        said = (
            f"{e.detail} (The project has its new owner; the task was not added.)"
            if owned
            else str(e.detail)
        )
        return _err(said, e.status_code)
    note = out["note"]
    if start == "in_progress":  # the task is there whatever this says: never an error from here on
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
