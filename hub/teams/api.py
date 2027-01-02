# pyright: reportOptionalSubscript=false

"""REST for teams, directives, pipeline, provision runs, files (docs/80-agent-teams-api.md). Private app only.
Permissions live in the service modules; the routes only authenticate and shape."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Body, Depends, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from sse_starlette.sse import EventSourceResponse

from hub.auth.deps import AuthContext, current_agent, get_db
from hub.db.conn import Database
from hub.mcp import handed
from hub.rooms.errors import HubError
from hub.teams import (
    card_folders,
    cloud,
    delivery,
    directive_files,
    directives,
    discipline,
    files,
    jobline,
    pipeline,
    provision,
    refusals,
    reports,
    reviews,
    service,
    sleep,
    stats,
    wake_rules,
)
from hub.teams import common as cm


async def _own_machine_only(
    request: Request, ctx: AuthContext = Depends(current_agent), db: Database = Depends(get_db)
) -> None:
    """One gate for every route that names a team, a directive or a task: a host's supervisor token (hub:teams reaches every
    team) acts only on teams whose host is its own machine. A team of another machine is a plain 404, like a missing one."""
    if not cm.host_bound(ctx):
        return
    p = request.path_params
    host = None
    if p.get("team"):
        ref = str(p["team"])
        row = await db.fetchone(
            "SELECT host FROM teams WHERE id=? OR (lower(name)=lower(?) AND status!='archived')",
            (ref, ref),
        )
        host = row["host"] if row else None
    elif p.get("did"):
        row = await db.fetchone(
            "SELECT t.host FROM goals g JOIN teams t ON t.id=g.team_id WHERE g.id=?", (p["did"],)
        )
        host = row["host"] if row else None
    elif p.get("task_id"):
        row = await db.fetchone(
            "SELECT t.host FROM tasks k JOIN teams t ON t.id=k.team_id WHERE k.message_id=?",
            (p["task_id"],),
        )
        host = row["host"] if row else None
    if host is not None and host != await cm.own_machine(db, ctx):
        raise HubError(404, "team not found")


router = APIRouter(tags=["teams"], dependencies=[Depends(_own_machine_only)])
Body_ = Body(default_factory=dict)


def _st(request: Request) -> Any:
    return request.app.state


# ------------------------------------------------------------------------------------------ teams
@router.get("/v1/teams")
async def list_teams(
    host: str | None = None,
    status: str | None = None,
    mine: int = 0,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    return {"teams": await service.list_teams(db, ctx, host=host, status=status, mine=bool(mine))}


@router.post("/v1/teams", status_code=201)
async def create_team(
    request: Request,
    response: Response,
    dry_run: bool = False,
    body: dict[str, Any] = Body(...),
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    out = await service.create_team(db, _st(request), ctx, body, dry_run=dry_run)
    if dry_run:
        response.status_code = 200
    return out


@router.get("/v1/team-cards")
async def team_cards(
    ctx: AuthContext = Depends(current_agent), db: Database = Depends(get_db)
) -> dict[str, Any]:
    return {"cards": await stats.all_team_cards(db, ctx)}


@router.get("/v1/needs-you")
async def needs_you(
    ctx: AuthContext = Depends(current_agent), db: Database = Depends(get_db)
) -> dict[str, Any]:
    return {"items": await pipeline.needs_you(db, ctx)}


@router.get("/v1/teams/{team}")
async def get_team(
    team: str, ctx: AuthContext = Depends(current_agent), db: Database = Depends(get_db)
) -> dict[str, Any]:
    return await service.get_team(db, ctx, team)


@router.patch("/v1/teams/{team}")
async def patch_team(
    team: str,
    request: Request,
    body: dict[str, Any] = Body(...),
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    return await service.update_team(db, _st(request), ctx, team, **body)


@router.delete("/v1/teams/{team}", response_model=None)
async def delete_team(
    team: str,
    request: Request,
    delete_files: int = 0,
    confirm: int = 0,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> Any:
    """204 when archived at once; 202 + {team, run} when the host has to tear it down first (`archive`, or `delete` with
    `?delete_files=1&confirm=1`, which also removes the home directory the host created)."""
    out = await service.delete_team(
        db, _st(request), ctx, team, delete_files=bool(delete_files), confirm=bool(confirm)
    )
    if out is None:
        return Response(status_code=204)
    return JSONResponse(out, status_code=202)


@router.get("/v1/teams/{team}/stats")
async def team_stats(
    team: str, ctx: AuthContext = Depends(current_agent), db: Database = Depends(get_db)
) -> dict[str, Any]:
    return await stats.team_stats(db, ctx, team)


def _lifecycle_route(action: str) -> None:
    async def handler(
        team: str,
        request: Request,
        ctx: AuthContext = Depends(current_agent),
        db: Database = Depends(get_db),
    ) -> dict[str, Any]:
        if action in (
            "pause",
            "resume",
        ):  # TASK-196: a lead pauses/resumes ITS team only; anyone else 403
            return await service.lead_lifecycle(db, _st(request), ctx, team, action)
        return await service.lifecycle(db, _st(request), ctx, team, action)

    handler.__name__ = f"team_{action}"
    router.add_api_route(f"/v1/teams/{{team}}/{action}", handler, methods=["POST"], status_code=202)


for _a in service.LIFECYCLE:
    _lifecycle_route(_a)


@router.post("/v1/teams/{team}/members", status_code=201)
async def add_member(
    team: str,
    request: Request,
    body: dict[str, Any] = Body(...),
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    return await service.add_member(db, _st(request), ctx, team, body)


@router.patch("/v1/teams/{team}/members/{agent_id}")
async def patch_member(
    team: str,
    agent_id: str,
    request: Request,
    body: dict[str, Any] = Body(...),
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    return await service.update_member(db, _st(request), ctx, team, agent_id, **body)


@router.delete("/v1/teams/{team}/members/{agent_id}", status_code=204)
async def remove_member(
    team: str,
    agent_id: str,
    request: Request,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> Response:
    await service.remove_member(db, _st(request), ctx, team, agent_id)
    return Response(status_code=204)


@router.post("/v1/teams/{team}/members/{agent_id}/sleep")
async def member_sleep(
    team: str,
    agent_id: str,
    request: Request,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    """RM-6 step 3a: Ayman or the team's lead puts one member to sleep (HUB_SLEEP_COMMAND_TEAMS; off by default). The answer is
    the run its host carries out; a refusal by the host is that run's error, in words (GET /v1/provision-runs/{id})."""
    return await service.member_sleep(db, _st(request), ctx, team, agent_id)


@router.post("/v1/teams/{team}/members/{agent_id}/restart")
async def member_restart(
    team: str,
    agent_id: str,
    request: Request,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    """Ayman or the team's lead restarts one member in its own session (new settings reach it). The host queues it and does it when
    nothing is lost by it; the run says whether it was queued."""
    return await service.member_restart(db, _st(request), ctx, team, agent_id)


@router.post("/v1/teams/{team}/room/sync")
async def room_sync(
    team: str,
    request: Request,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    return await service.room_sync(db, _st(request), ctx, team)


@router.put("/v1/teams/{team}/member-state")
async def member_state(
    team: str,
    request: Request,
    body: dict[str, Any] = Body(...),
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    m = body.get("members")
    if not isinstance(m, list):
        raise HubError(422, "members must be a list")
    return await service.report_member_state(
        db,
        _st(request),
        ctx,
        team,
        m,
        body.get("host"),
        body.get("pause"),
        body.get("doorbell_results"),
    )


@router.put("/v1/teams/{team}/card-folders/{card}")
async def card_folder(
    team: str,
    card: str,
    request: Request,
    body: dict[str, Any] = Body(...),
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    seen = body.get("seen")
    if not isinstance(seen, dict):
        raise HubError(422, "seen must be an object")
    return await card_folders.report(
        db, _st(request), ctx, team, card, str(body.get("host") or ""), seen
    )


@router.get("/v1/teams/{team}/links")
async def get_links(
    team: str, ctx: AuthContext = Depends(current_agent), db: Database = Depends(get_db)
) -> dict[str, Any]:
    return {"links": await service.list_links(db, ctx, team)}


@router.post("/v1/teams/{team}/links", status_code=201)
async def post_link(
    team: str,
    request: Request,
    body: dict[str, Any] = Body(...),
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    return await service.add_link(
        db, _st(request), ctx, team, str(body.get("url", "")), str(body.get("label", ""))
    )


@router.delete("/v1/teams/{team}/links/{link_id}", status_code=204)
async def del_link(
    team: str,
    link_id: str,
    request: Request,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> Response:
    await service.delete_link(db, _st(request), ctx, team, link_id)
    return Response(status_code=204)


@router.post("/v1/teams/{team}/post")
async def post_to_team(
    team: str,
    request: Request,
    body: dict[str, Any] = Body(...),
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    return await service.team_post(
        db, _st(request), ctx, team, str(body.get("text", "")), body.get("mention")
    )


# ------------------------------------------------------------------------------------------ files
@router.get("/v1/teams/{team}/files")
async def get_files(
    team: str, ctx: AuthContext = Depends(current_agent), db: Database = Depends(get_db)
) -> dict[str, Any]:
    return await files.list_files(db, ctx, team)


@router.post("/v1/teams/{team}/files", status_code=201)
async def upload_file(
    team: str,
    request: Request,
    response: Response,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    """multipart/form-data, field `file`. The size is checked from Content-Length BEFORE the body is parsed (parsing spools to a
    temporary file), and the team is authorised first, so an outsider or an oversized upload costs nothing."""
    await cm.visible_team(db, ctx, team)
    raw = request.headers.get("content-length", "")
    if not raw.isdigit():
        raise HubError(411, "Content-Length is required")
    if int(raw) > files.MAX_FILE + 64 * 1024:  # the file cap plus room for the multipart framing
        raise HubError(413, "file exceeds 10 MB")
    form = await request.form(max_files=1, max_fields=4)
    up = form.get("file")
    if up is None or isinstance(up, str):
        raise HubError(422, "multipart field `file` is required")
    data = await up.read(files.MAX_FILE + 1)  # never buffer more than the cap
    out, created = await files.save_file(db, _st(request), ctx, team, up.filename or "file", data)
    if not created:
        response.status_code = 200
    return out


@router.get("/v1/teams/{team}/files/{file_id}")
async def download_file(
    team: str,
    file_id: str,
    request: Request,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> FileResponse:
    meta, path = await files.open_file(db, _st(request), ctx, team, file_id)
    return FileResponse(
        path,
        media_type=meta["mime"],
        filename=meta["name"],
        content_disposition_type="attachment",
        headers={"X-Content-Type-Options": "nosniff"},
    )


@router.delete("/v1/teams/{team}/files/{file_id}", status_code=204)
async def delete_file(
    team: str,
    file_id: str,
    request: Request,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> Response:
    await files.delete_file(db, _st(request), ctx, team, file_id)
    return Response(status_code=204)


# ------------------------------------------------------------------------------------- directives
@router.get("/v1/directives")
async def list_directives(
    team: str | None = None,
    status: str = "active",
    assignee: str | None = None,
    limit: int = 100,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    return await directives.list_directives(
        db, ctx, team=team, status=status, assignee=assignee, limit=limit
    )


@router.post("/v1/directives", status_code=201)
async def create_directive(
    request: Request,
    body: dict[str, Any] = Body(...),
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    return await directives.create_directive(
        db, _st(request), ctx, title=str(body.get("title", "")), definition_of_done=str(body.get("definition_of_done", "")),
        due_at=body.get("due_at"), details=body.get("details"), rank=body.get("rank"), file_ids=body.get("file_ids"),
        assign=body.get("assign"),
    )  # fmt: skip


@router.post("/v1/directive-files", status_code=201)
async def upload_directive_file(
    request: Request,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    """multipart field `file`; the id goes into `file_ids` of the directive being created. Size and scope are checked before the body."""
    if "hub:directives" not in ctx.scopes:
        raise HubError(403, "missing scope hub:directives")
    name, data = await read_upload(request)
    return await directive_files.upload(db, _st(request), ctx, name, data)


async def read_upload(request: Request) -> tuple[str, bytes]:
    raw = request.headers.get("content-length", "")
    if not raw.isdigit():
        raise HubError(411, "Content-Length is required")
    if int(raw) > files.MAX_FILE + 64 * 1024:
        raise HubError(413, "file exceeds 10 MB")
    form = await request.form(max_files=1, max_fields=4)
    up = form.get("file")
    if up is None or isinstance(up, str):
        raise HubError(422, "multipart field `file` is required")
    return up.filename or "file", await up.read(files.MAX_FILE + 1)


@router.get("/v1/directives/{did}/files/{file_id}")
async def download_directive_file(
    did: str,
    file_id: str,
    request: Request,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> FileResponse:
    meta, path = await directives.open_file(db, _st(request), ctx, did, file_id)
    return FileResponse(
        path,
        media_type=meta["mime"],
        filename=meta["name"],
        content_disposition_type="attachment",
        headers={"X-Content-Type-Options": "nosniff"},
    )


@router.get("/v1/directives/{did}")
async def get_directive(
    did: str, ctx: AuthContext = Depends(current_agent), db: Database = Depends(get_db)
) -> dict[str, Any]:
    return await directives.get_directive(db, ctx, did)


@router.patch("/v1/directives/{did}")
async def patch_directive(
    did: str,
    request: Request,
    body: dict[str, Any] = Body(...),
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    return await directives.update_directive(db, _st(request), ctx, did, **body)


@router.put("/v1/directives/{did}/assign")
async def assign_directive(
    did: str,
    request: Request,
    body: dict[str, Any] = Body(...),
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    return await directives.assign_directive(db, _st(request), ctx, did, body)


@router.delete("/v1/directives/{did}", status_code=204)
async def archive_directive(
    did: str,
    request: Request,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> Response:
    await directives.archive_directive(db, _st(request), ctx, did)
    return Response(status_code=204)


# -------------------------------------------------------------------------------------- pipeline
@router.get("/v1/teams/{team}/pipeline")
async def get_pipeline(
    team: str,
    assignee: str | None = None,
    stages: str | None = None,
    include_complete: str = "recent",  # finished cards of the last 7 days; "all": every one of them
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    return await pipeline.list_pipeline(
        db,
        ctx,
        team,
        assignee=assignee,
        stages=[s for s in (stages or "").split(",") if s],
        include_complete=include_complete,
    )


@router.get("/v1/agents/me/pending")
async def pending_directives(
    ctx: AuthContext = Depends(current_agent), db: Database = Depends(get_db)
) -> dict[str, Any]:
    """TASK-210: the directives this agent holds (identity from the token), unacknowledged first. hub_channel reads it at every start."""
    return await delivery.pending(db, ctx.agent_id)


def _version(body: dict[str, Any]) -> int:
    v = body.get("version")
    if not isinstance(v, int) or isinstance(v, bool):
        raise HubError(422, "version must be an integer")
    return v


@router.post("/v1/directives/{did}/ack")
async def ack_directive(
    did: str,
    request: Request,
    body: dict[str, Any] = Body(...),
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    v = _version(body)
    acc = body.get("acceptance")
    if acc is not None and not isinstance(acc, list):
        raise HubError(422, "acceptance must be a list")
    return await delivery.ack(db, _st(request), ctx, did, v, str(body.get("plan") or ""), acc)


@router.post("/v1/directives/{did}/questions", status_code=201)
async def ask_directive(
    did: str,
    request: Request,
    body: dict[str, Any] = Body(...),
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    return await reports.ask(
        db,
        _st(request),
        ctx,
        did,
        _version(body),
        body.get("questions") or [],
        body.get("assumptions") or "",
    )


@router.post("/v1/directives/{did}/questions/{qid}/answer")
async def answer_directive(
    did: str,
    qid: str,
    request: Request,
    body: dict[str, Any] = Body(...),
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    return await reports.answer(db, _st(request), ctx, did, qid, body.get("answer") or "")


@router.post("/v1/directives/{did}/reports", status_code=201)
async def report_directive(
    did: str,
    request: Request,
    body: dict[str, Any] = Body(...),
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    return await reports.report(
        db,
        _st(request),
        ctx,
        did,
        _version(body),
        body.get("items") or [],
        body.get("summary") or "",
    )


@router.post("/v1/directives/{did}/reports/{rid}/decision")
async def decide_report(
    did: str,
    rid: str,
    request: Request,
    body: dict[str, Any] = Body(...),
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    if not isinstance(body.get("accept"), bool):
        raise HubError(422, "accept must be true or false")
    return await reports.decide(
        db, _st(request), ctx, did, rid, body["accept"], body.get("note") or ""
    )


@router.get("/v1/agents/me/pipeline-brief")
async def pipeline_brief(
    ctx: AuthContext = Depends(current_agent), db: Database = Depends(get_db)
) -> dict[str, Any]:
    """TASK-188: the live block a team member gets at every SessionStart (startup, clear, compact): its teams, its open pipeline tasks and
    the rule. Identity from the token only; no message content."""
    handed.forget(ctx.agent_id)
    return await discipline.brief(db, ctx.agent_id)


@router.post("/v1/teams/{team}/tasks", status_code=201)
async def add_task(
    team: str,
    request: Request,
    body: dict[str, Any] = Body(...),
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    return await pipeline.add_task(
        db, _st(request), ctx, team, str(body.get("title", "")), str(body.get("details") or ""), assignee=body.get("assignee"),
        directive_id=body.get("directive_id"), priority=body.get("priority"), due_at=body.get("due_at"),
        parent_id=body.get("parent_id"), after=body.get("after"),
    )  # fmt: skip


@router.put("/v1/tasks/{task_id}/parent")
async def set_parent(
    task_id: str,
    request: Request,
    body: dict[str, Any] = Body(...),
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    parent = body.get("parent_id")
    if parent is not None and not isinstance(parent, str):
        raise HubError(422, "parent_id is a card id or null")
    return await pipeline.set_parent(db, _st(request), ctx, task_id, parent)


@router.put("/v1/tasks/{task_id}/priority")
async def set_priority(
    task_id: str,
    request: Request,
    body: dict[str, Any] = Body(...),
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    """Lead of the card's team or owner: raise or lower an open card's priority."""
    priority = str(body.get("priority") or "")
    return await pipeline.set_priority(db, _st(request), ctx, task_id, priority)


@router.put("/v1/tasks/{task_id}/stage")
async def move_task(
    task_id: str,
    request: Request,
    body: dict[str, Any] = Body(...),
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    reviewer, second = body.get("reviewer"), body.get("second_reviewer")
    return await pipeline.move_task(
        db, _st(request), ctx, task_id, str(body.get("stage", "")), body.get("note"),
        reviewer=str(reviewer) if reviewer else None, second_reviewer=str(second) if second else None, until=body.get("until"),
    )  # fmt: skip


@router.post("/v1/tasks/{task_id}/verdict")
async def verdict(
    task_id: str,
    request: Request,
    body: dict[str, Any] = Body(...),
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    """PIPELINE-TRUTH C: APPROVE or CHANGES on a card in review (also update_task's `verdict`)."""
    return await reviews.verdict(
        db,
        _st(request),
        ctx,
        task_id,
        str(body.get("verdict", "")),
        body.get("note"),
        str(body.get("sha") or ""),
    )


@router.get("/v1/tasks/{task_id}/reviews")
async def card_reviews(
    task_id: str, ctx: AuthContext = Depends(current_agent), db: Database = Depends(get_db)
) -> dict[str, Any]:
    """Who was asked to check the card and what each said, per commit (sha "" = what stands now). The ship tool reads it."""
    return {"reviews": await reviews.verdicts(db, ctx, task_id)}


@router.post("/v1/tasks/{task_id}/shipped")
async def shipped(
    task_id: str,
    request: Request,
    body: dict[str, Any] = Body(...),
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    """The ship tool merged `sha` for this card and the check passed: the lead's own ship is their review of it."""
    return await reviews.shipped(db, _st(request), ctx, task_id, str(body.get("sha") or ""))


@router.post("/v1/tasks/{task_id}/reassign")
async def reassign(
    task_id: str,
    request: Request,
    body: dict[str, Any] = Body(...),
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    """Lead or owner: give an open card to another member."""
    return await pipeline.reassign(db, _st(request), ctx, task_id, str(body.get("assignee") or ""))


@router.post("/v1/tasks/{task_id}/another-model")
async def another_model(
    task_id: str,
    request: Request,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    """Item 41: the press "Give it to another model" on a card the model refused. The lead of its team (not for its own card) or Ayman."""
    return await refusals.give(db, _st(request), ctx, task_id)


@router.post("/v1/tasks/{task_id}/block")
async def block_task(
    task_id: str,
    request: Request,
    body: dict[str, Any] = Body(...),
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    return await pipeline.block_task(
        db,
        _st(request),
        ctx,
        task_id,
        str(body.get("on_kind", "")),
        str(body.get("on_id", "")),
        str(body.get("reason", "")),
        body.get("until"),
    )


@router.post("/v1/tasks/{task_id}/unblock")
async def unblock_task(
    task_id: str,
    request: Request,
    body: dict[str, Any] = Body_,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    return await pipeline.unblock_task(db, _st(request), ctx, task_id, body.get("note"))


@router.post("/v1/tasks/{task_id}/cloud-start")
async def cloud_start(
    task_id: str,
    request: Request,
    body: dict[str, Any] = Body(...),
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    """NIGHT-8: a cloud session for this ONE card at a named commit, by the owner or the team's lead."""
    r, team = await pipeline._load(db, ctx, task_id)  # noqa: SLF001
    await cm.need_manage(db, ctx, team)
    now = datetime.now(UTC)
    why = await cloud.start_card(
        db, request.app.state.wake, task_id, str(body.get("commit", "")), now
    )
    if why:
        raise HubError(409, f"not started: {why}")
    return {"started": task_id, "live": len(await cloud.live(db, now))}


# ---------------------------------------------------------------------------------- provision runs
@router.get("/v1/provision-runs")
async def pending_runs(
    state: str = "requested",
    host: str | None = None,
    team: str | None = None,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    return {"runs": await provision.pending(db, ctx, state=state, host=host, team=team)}


@router.get("/v1/doorbells")
async def host_doorbells(
    request: Request,
    host: str | None = None,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    """WAKE-IDLE-FAST: the members of this machine's teams to ring now (polled by the supervisor every second, like the runs)."""
    if not provision._can_drive(ctx):  # noqa: SLF001
        raise HubError(403, "only a director/host identity can ask for doorbells")
    if not _st(request).settings.wake_ladder:
        return {"doorbells": []}
    from hub.delivery import ladder

    host = await provision._only_own_host(db, ctx, None) or host  # noqa: SLF001
    return {"doorbells": await ladder.collect_for_host(db, host) if host else []}


@router.get("/v1/job-line")
async def host_job_line(
    host: str | None = None,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    """RM-4: the cards of this machine's teams as agent-job's queue needs them (the supervisor writes the answer to a local
    file). The same callers as the doorbells."""
    if not provision._can_drive(ctx):  # noqa: SLF001
        raise HubError(403, "only a director/host identity can ask for the job line")
    host = await provision._only_own_host(db, ctx, None) or host  # noqa: SLF001
    return await jobline.for_host(db, host or "")


@router.put("/v1/sleepers/{agent_id}")
async def set_sleeper(
    agent_id: str,
    request: Request,
    body: dict[str, Any] = Body(...),
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    """RM-6: a host's supervisor says it closed a member of its own to sleep (`asleep` true) or opened it again."""
    if not provision._can_drive(ctx):  # noqa: SLF001
        raise HubError(403, "only a director/host identity can put a member to sleep or wake it")
    host = await provision._only_own_host(db, ctx, None) or str(body.get("host") or "")  # noqa: SLF001
    if not isinstance(body.get("asleep"), bool):
        raise HubError(422, "asleep is true or false")
    changed = await sleep.set_asleep(db, host, agent_id, body["asleep"], ctx.agent_id)
    if changed:
        await request.app.state.presence.changed(agent_id)
    return {"agent": agent_id, "asleep": body["asleep"], "changed": changed}


@router.get("/v1/sleepers/{agent_id}")
async def sleeper_reasons(
    agent_id: str,
    host: str | None = None,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    """RM-6 step 3a: what the hub holds against this member sleeping, asked by its host at the moment it would close it."""
    if not provision._can_drive(ctx):  # noqa: SLF001
        raise HubError(403, "only a director/host identity can ask this")
    host = await provision._only_own_host(db, ctx, None) or host  # noqa: SLF001
    if not await db.fetchone(
        "SELECT 1 FROM team_members m JOIN teams t ON t.id=m.team_id"
        " WHERE m.agent_id=? AND m.removed_at IS NULL AND t.host=?",
        (agent_id, host or ""),
    ):
        raise HubError(404, "no such member on that machine")
    return {"reasons": await sleep.hub_reasons(db, agent_id, datetime.now(UTC))}


@router.get("/v1/sleepers")
async def sleepers(
    host: str | None = None,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    """RM-6: the members this machine closed to sleep, each with why it is to be opened now (null: let it sleep)."""
    if not provision._can_drive(ctx):  # noqa: SLF001
        raise HubError(403, "only a director/host identity can ask who sleeps")
    host = await provision._only_own_host(db, ctx, None) or host  # noqa: SLF001
    at = datetime.now(UTC)
    rows = await db.fetchall(
        "SELECT agent_id, since FROM asleep WHERE host=? ORDER BY since", (host or "",)
    )
    got = []
    for r in rows:
        why = await wake_rules.why_wake(db, r["agent_id"], at)
        got.append({"agent": r["agent_id"], "since": r["since"], "wake": why})
    # the host opens them in this order: the most important reason first, then who sleeps longest
    order = {why: n for n, why in enumerate(wake_rules.ORDER)}
    got.sort(key=lambda s: order.get(s["wake"] or "", len(order)))
    return {"sleepers": got}


@router.get("/v1/provision-runs/{run_id}")
async def get_run(
    run_id: str, ctx: AuthContext = Depends(current_agent), db: Database = Depends(get_db)
) -> dict[str, Any]:
    return await provision.get_run(db, ctx, run_id)


@router.get("/v1/provision-runs/{run_id}/spec")
async def run_spec(
    run_id: str,
    request: Request,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    out = await provision.team_spec(db, ctx, run_id)
    if _st(request).settings.team_dev_channel:  # the host renders the launch scripts
        out["team_dev_channel"] = True
    if _st(request).settings.pipeline_truth:  # the host installs the git hooks
        out["pipeline_truth"] = True
    if _st(request).settings.team_autocompact_pct:
        out["team_autocompact_pct"] = _st(request).settings.team_autocompact_pct
    return out


@router.post("/v1/provision-runs/{run_id}/claim")
async def claim_run(
    run_id: str,
    request: Request,
    body: dict[str, Any] = Body_,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    return await provision.claim_run(db, _st(request), ctx, run_id, body.get("claimed_by"))


@router.post("/v1/provision-runs/{run_id}/steps")
async def run_step(
    run_id: str,
    request: Request,
    body: dict[str, Any] = Body(...),
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    return await provision.step(
        db,
        _st(request),
        ctx,
        run_id,
        str(body.get("step", "")),
        str(body.get("state", "")),
        body.get("detail"),
    )


@router.post("/v1/provision-runs/{run_id}/finish")
async def finish_run(
    run_id: str,
    request: Request,
    body: dict[str, Any] = Body(...),
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    return await provision.finish_run(
        db,
        _st(request),
        ctx,
        run_id,
        str(body.get("state", "")),
        body.get("team_status"),
        body.get("detail"),
    )


@router.get("/v1/teams/{team}/provision-runs")
async def team_runs(
    team: str, ctx: AuthContext = Depends(current_agent), db: Database = Depends(get_db)
) -> dict[str, Any]:
    return {"runs": await provision.list_runs(db, ctx, team)}


@router.get("/v1/teams/{team}/provision-runs/stream")
async def run_stream(
    team: str,
    run: str | None = Query(default=None),
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> EventSourceResponse:
    gen = provision.stream(db, ctx, team, run)
    first = (
        await gen.__anext__()
    )  # authorise and snapshot BEFORE the response starts: errors are proper HTTP errors

    async def frames() -> AsyncIterator[dict[str, str]]:
        try:
            yield {"event": first[0], "data": json.dumps(first[1])}
            async for ev, data in gen:
                yield {"event": ev, "data": json.dumps(data)}
        finally:
            await gen.aclose()

    return EventSourceResponse(frames(), ping=15)
