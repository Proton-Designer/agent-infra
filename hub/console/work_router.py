"""Work page routes (CC-4). Owner cookie + CSRF like the rest of the console; PRIVATE app only. Every action goes
through the existing services (goals, messages, the dashboard assign), so scopes, limits and audit are the same
as for any caller; this module adds no write path of its own."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from hub.auth.audit import audit
from hub.auth.deps import AuthContext, get_db
from hub.auth.limiter import client_ip
from hub.console import confirm as step2
from hub.console import service, work
from hub.console.text import reveal
from hub.dashboard import auth
from hub.dashboard.router import _owner_or_redirect, do_assign, render
from hub.delivery import tasks as task_svc
from hub.goals import service as goals
from hub.limits import get_limits
from hub.messages import service as messages
from hub.rooms.errors import HubError

router = APIRouter(prefix="/dashboard", tags=["console"], include_in_schema=False)


def _filters(request: Request) -> work.Filters:
    q = request.query_params
    return work.Filters(
        q.get("goal", ""),
        q.get("agent", ""),
        q.get("state", ""),
        q.get("device", ""),
        q.get("show", "active"),
    )


async def _chrome(request: Request, ctx: AuthContext) -> dict:
    bar = await service.status_bar(get_db(request), request.app.state, ctx.agent_id)
    return {"bar": bar, "paused": bar["paused"], "active": "work"}


async def _board(
    request: Request, flash: dict | None = None, confirm: dict | None = None
) -> HTMLResponse:
    view = await work.work_view(get_db(request), _filters(request))
    return render(request, "console/_work_board.html", view=view, flash=flash, confirm=confirm)


def _msg(e: HTTPException) -> str:
    d = e.detail
    return str(d if isinstance(d, str) else (d or {}).get("message", "refused"))[:160]


@router.get("/work/board", response_class=HTMLResponse)
@router.get("/work", response_class=HTMLResponse)
async def work_page(request: Request) -> Response:
    got = await _owner_or_redirect(request)
    if isinstance(got, Response):
        return got
    db = get_db(request)
    async with db.write() as c:
        await audit(c, got.agent_id, "dashboard.view", "work", {"ip": client_ip(request)})
    view = await work.work_view(db, _filters(request))
    return render(
        request, "console/work.html", view=view, flash=None, **await _chrome(request, got)
    )


@router.get("/fragments/work", response_class=HTMLResponse)
async def work_fragment(request: Request, ctx: AuthContext = Depends(auth.owner)) -> HTMLResponse:
    return await _board(request)


async def _act(request: Request, what, ok: str) -> HTMLResponse:  # noqa: ANN001
    """Run one owner action; show the service's refusal text instead of swallowing it."""
    auth.check_csrf(request)
    try:
        partial = await what()
        if isinstance(
            partial, str
        ):  # a partial success (e.g. task created but not linked): amber, not green
            flash = {"ok": True, "level": "warn", "text": partial}
        else:
            flash = {"ok": True, "level": "ok", "text": ok}
    except HTTPException as e:  # HubError is an HTTPException
        flash = {"ok": False, "text": f"not done: {_msg(e)} ({e.status_code})"}
    return await _board(request, flash)


@router.post("/work/goals", response_class=HTMLResponse)
async def create_goal(
    request: Request,
    title: str = Form(max_length=200),
    why: str = Form(default="", max_length=4000),
    target_date: str = Form(default="", max_length=10),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    db = get_db(request)
    return await _act(
        request,
        lambda: goals.create_goal(db, ctx, title, why=why or None, target_date=target_date or None),
        "goal created",
    )


@router.post("/work/goals/{goal_id}/status", response_class=HTMLResponse)
async def goal_status(
    goal_id: str,
    request: Request,
    status: str = Form(max_length=10),
    confirm: str = Form(default="", max_length=3),
    ct: str = Form(default="", max_length=80),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    db = get_db(request)
    v = "none"
    if status in ("done", "dropped") and confirm == "yes":
        auth.check_csrf(request)
        v = step2.verdict(ct, f"goal-{status}", goal_id, ctx.agent_id)
        if v != "ok":
            await step2.denied(db, request, ctx.agent_id, f"goal-{status}", goal_id, v)
            if v == "used":  # a double submit: the first request already did it
                return await _board(
                    request,
                    {
                        "ok": True,
                        "level": "warn",
                        "text": "That confirmation was already used: nothing changed.",
                    },
                )
    if status in ("done", "dropped") and v != "ok":
        # Real two-step: the server renders a confirmation that names the goal and the new status; only the
        # confirm button inside it carries confirm=yes (the normal status form never does).
        auth.check_csrf(request)
        g = await db.fetchone("SELECT id, title FROM goals WHERE id=?", (goal_id,))
        if g is None:
            return await _board(request, {"ok": False, "text": "not done: goal not found (404)"})
        return await _board(
            request,
            confirm={
                "goal": g["id"],
                "title": reveal(g["title"]),
                "status": status,
                "ct": step2.mint(f"goal-{status}", goal_id, ctx.agent_id),
            },
        )
    return await _act(
        request, lambda: goals.update_goal(db, ctx, goal_id, status=status), f"goal {status}"
    )


@router.post("/work/tasks", response_class=HTMLResponse)
async def create_task(
    request: Request,
    title: str = Form(max_length=200),
    spec: str = Form(max_length=15000),
    room: str = Form(max_length=64),
    goal_id: str = Form(default="", max_length=64),
    assignee: str = Form(default="", max_length=64),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    db = get_db(request)

    async def run() -> str | None:
        if goal_id:  # fail BEFORE posting: the goal must exist and the owner must be allowed to file under it
            if "hub:goals" not in ctx.scopes:
                raise HTTPException(
                    403, detail="missing scope hub:goals (needed to file a task under a goal)"
                )
            await goals.get_goal(db, ctx, goal_id)
        sent = await messages.send_message(
            db, ctx, room, f"{title}\n\n{spec}", data={"task": {"title": title, "spec": spec, "inputs": []}},
            kind="task", task=True, limits=get_limits(request.app.state),
        )  # fmt: skip
        await messages.notify_committed(request.app.state, db, sent, ctx.agent_id)
        async with (
            db.write() as c
        ):  # audited as soon as the task exists, whatever happens to the link
            await audit(
                c,
                ctx.agent_id,
                "console.task",
                sent["id"],
                {"room": room, "goal": goal_id or None, "ip": client_ip(request)},
            )
        problems = []
        if goal_id:
            try:
                await goals.link_task(db, ctx, sent["id"], goal_id)
            except HTTPException as e:
                problems.append(f"NOT filed under the goal: {_msg(e)} ({e.status_code})")
        if (
            assignee
        ):  # the same owner action as the card's Assign: a fixed DM, the agent claims it itself
            try:
                await do_assign(request, ctx, sent["id"], assignee)
            except HTTPException as e:
                problems.append(f"NOT assigned to {assignee[:40]}: {_msg(e)} ({e.status_code})")
        return ("task created but " + "; ".join(problems)) if problems else None

    return await _act(request, run, "task created")


@router.post("/work/tasks/{message_id}/state", response_class=HTMLResponse)
async def task_state(
    message_id: str,
    request: Request,
    state: str = Form(max_length=20),
    note: str = Form(default="", max_length=2000),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    """Move a task along as the owner: claim (submitted -> working) or one of the hub's own transitions. The same
    service the agents use, so the transition rules, pause, budget and the audit row apply; the update is announced."""
    db = get_db(request)
    st = request.app.state

    async def run() -> None:
        row = await db.fetchone("SELECT state FROM tasks WHERE message_id=?", (message_id,))
        if row is None:
            raise HTTPException(404, detail={"code": "not_found", "message": "no such task"})
        if row["state"] == "submitted" and state == "working":
            await task_svc.claim_task(db, ctx, message_id, get_limits(st), st.notifier)
        else:
            await task_svc.update_task(
                db, ctx, message_id, state, note.strip() or None, None, get_limits(st), st.notifier
            )

    return await _act(request, run, f"task {state.replace('_', ' ')}")


@router.post("/work/tasks/{message_id}/goal", response_class=HTMLResponse)
async def link_task(
    message_id: str,
    request: Request,
    goal_id: str = Form(default="", max_length=64),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    db = get_db(request)
    return await _act(
        request,
        lambda: goals.link_task(db, ctx, message_id, goal_id or None),
        "task moved" if goal_id else "task unfiled",
    )


@router.post("/work/tasks/{message_id}/assign", response_class=HTMLResponse)
async def assign(
    message_id: str,
    request: Request,
    agent_id: str = Form(max_length=64),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    return await _act(
        request,
        lambda: do_assign(request, ctx, message_id, agent_id),
        f"assigned to {agent_id[:40]}",
    )


__all__ = ["router", "HubError"]
