"""PIPELINE-TRUTH B: the git hook's and `hub-card`'s one endpoint (plain HTTP: no MCP tool, nothing in any session's context).
404 while HUB_PIPELINE_TRUTH is off."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from hub.auth.deps import AuthContext, current_agent, get_db
from hub.db.conn import Database
from hub.delivery import tasks
from hub.limits import get_limits
from hub.rooms.errors import HubError
from hub.teams import binding, blocking, coverage, late, pipeline, reviews, truth
from hub.teams import common as cm

router = APIRouter(tags=["pipeline"])


class Branch(BaseModel):
    op: Literal["commit", "new", "bind"] = "commit"
    repo: str = Field(max_length=400)
    branch: str = Field(max_length=120)
    sha: str = Field(max_length=40)
    cards: list[str] = Field(default_factory=list, max_length=5)
    none: bool = False
    patch_id: str = Field(default="", max_length=40)
    task_id: str = Field(default="", max_length=64)
    title: str = Field(default="", max_length=200)


@router.post("/v1/pipeline/branch")
async def branch(
    body: Branch,
    request: Request,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    if not truth.ON:
        raise HTTPException(
            404, detail={"code": "not_found", "message": "HUB_PIPELINE_TRUTH is off"}
        )
    state = request.app.state
    where = (body.repo, body.branch, body.sha)
    if body.op == "new":
        return await binding.new(db, state, ctx, *where, body.title)
    if body.op == "bind":
        return await binding.bind(db, state, ctx, *where, body.task_id)
    return await binding.commit(
        db, state, ctx, *where, cards=body.cards, none=body.none, patch_id=body.patch_id
    )


@router.post("/v1/teams/{team}/pipeline-history")
async def history(
    team: str, ctx: AuthContext = Depends(current_agent), db: Database = Depends(get_db)
) -> dict[str, Any]:
    """Owner or this team's lead: what is on main of the team's repository now is history, not drift."""
    if not truth.ON:
        raise HTTPException(
            404, detail={"code": "not_found", "message": "HUB_PIPELINE_TRUTH is off"}
        )
    t = await cm.visible_team(db, ctx, team)
    await cm.need_manage(db, ctx, t)
    repo = Path(str(t["home_dir"] or "")).name
    if not repo:
        raise HTTPException(409, detail={"code": "conflict", "message": "the team has no folder"})
    await truth.mark_history(db, ctx.agent_id, repo)
    return {"repo": repo}


class Repo(BaseModel):
    repo: str = Field(max_length=400)
    hooks: Literal["ok", "missing"]
    machine: str = Field(default="", max_length=64)
    branch: str = Field(default="", max_length=80)


@router.post("/v1/pipeline/repo")
async def register_repo(
    body: Repo, ctx: AuthContext = Depends(current_agent), db: Database = Depends(get_db)
) -> dict[str, Any]:
    """PIPELINE-DERIVE step 8: a session's repository and whether the git hooks are there."""
    if not truth.ON:
        raise HTTPException(
            404, detail={"code": "not_found", "message": "HUB_PIPELINE_TRUTH is off"}
        )
    return await coverage.register(
        db, ctx.agent_id, body.repo, body.hooks, body.machine, body.branch
    )


class Check(BaseModel):
    point: Literal["commit", "merge"]
    repo: str = Field(max_length=400)
    branch: str = Field(max_length=120)
    cards: list[str] = Field(default_factory=list, max_length=10)
    none: bool = False
    merged: list[str] = Field(default_factory=list, max_length=blocking.MAX_MERGED)
    branches: list[str] = Field(default_factory=list, max_length=blocking.MAX_BRANCHES)


@router.post("/v1/pipeline/check")
async def check(
    body: Check,
    request: Request,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    """PIPELINE-TRUTH F: the commit-msg hook asks before git commits. The gate's mode decides; off or observe never blocks."""
    notifier = request.app.state.notifier
    if cm.is_owner(ctx):
        return {"block": False, "line": ""}
    if body.point == "merge":
        return await blocking.merge(
            db, notifier, ctx.agent_id, body.cards, body.none, body.merged,
            body.repo, [b[:120] for b in body.branches],
        )  # fmt: skip
    return await blocking.commit(
        db, notifier, ctx.agent_id, body.repo, body.branch, body.cards, body.none
    )


class Dispatch(BaseModel):
    to: str = Field(
        min_length=1, max_length=80
    )  # the member: agent id, or its window name ("eng2")
    card_id: str = Field(default="", max_length=64)
    title: str = Field(default="", max_length=60)
    details: str = Field(default="", max_length=15000)
    team: str = Field(default="", max_length=80)
    review: bool = False  # the send asks the member to review card_id
    second: bool = False  # with `review`: beside the reviewer it has, not in their place
    after: str = Field(default="", max_length=80)  # a new card: <id> or live:<id> it starts after


async def _ask(db: Database, state: Any, ctx: AuthContext, body: Dispatch) -> dict[str, Any]:
    """`--review`: the member is named the card's reviewer (`second`: beside the one it has). A card in progress is put in review by the request itself (CARD-TRUTH B4: the
    reviewer's verdict used to be refused "card not waiting in review" because nobody moved it); a card in backlog or blocked is not moved
    (nothing handed in), and nothing is reassigned."""
    if not body.card_id:
        raise HubError(422, "a review is of a card: give its id")
    card, team = await pipeline._load(db, ctx, body.card_id)  # noqa: SLF001
    await cm.need_manage(db, ctx, team)
    member = await _member(db, team["id"], body.to)
    if member is None:
        raise HubError(422, f"no one member of {team['id']} is called {body.to}")
    await reviews.check_reviewer(db, team["id"], card["assignee_id"], member)  # never its own
    stage = pipeline.stage_of(card["state"], card["on_kind"] is not None)
    line = f"{member} is its reviewer"
    if stage == "complete":  # nothing is left to review, and a verdict would move nothing
        said = f"asked after it was finished: a review by {member}"
        await get_limits(state).guard_paused(db, ctx)
        await late.keep(db, ctx.agent_id, body.card_id, said)
        return {
            "task_id": body.card_id, "stage": stage, "assignee_id": card["assignee_id"],
            "line": f"that card is {card['state']}: nobody is asked to review it. {tasks.instead(card['state'], 'review')}",
        }  # fmt: skip
    asked = await reviews.pending(db, body.card_id, member)
    was = [r["reviewer_id"] for r in await reviews.named(db, body.card_id)]
    # who is asked already keeps their place; else this is the reviewer, or the second one
    first = member if not (asked or body.second) else None
    second = member if body.second and not asked else None
    if stage == "in_progress":
        await get_limits(state).guard_paused(db, ctx)
        await pipeline.move_task(
            db, state, ctx, body.card_id, "review", reviewer=first, second_reviewer=second
        )  # moves it, and asks unless this reviewer was already asked
        stage = "review"
        line = f"{member} is named its reviewer; the card is now in review"
        if asked:
            line = f"{member} is its reviewer; the card is now in review"
    elif not asked:  # asked once is asked
        await get_limits(state).guard_paused(db, ctx)
        await pipeline._ask_review(  # noqa: SLF001
            db, state, ctx, team, card, first, second, again=False
        )  # fmt: skip
        line = f"{member} is named its reviewer"
    now = [r["reviewer_id"] for r in await reviews.named(db, body.card_id)]
    if len(now) == 2:
        line += f" (it has two: {' and '.join(now)})"
    if left := [who for who in was if who not in now]:
        line += f"; {left[0]} no longer is (--second-review names one beside the first)"
    if stage != "review":
        line = f"{line}; the card is {stage}: nothing is handed in, a verdict is refused until it is in progress or in review"
    return {
        "task_id": body.card_id,
        "stage": stage,
        "assignee_id": card["assignee_id"],
        "line": line,
    }


async def _member(db: Database, team_id: str, name: str) -> str | None:
    rows = await db.fetchall(
        "SELECT agent_id FROM team_members WHERE team_id=? AND removed_at IS NULL", (team_id,)
    )
    ids = [r["agent_id"] for r in rows]
    if name in ids:
        return name
    short = [i for i in ids if i.removeprefix(f"{team_id}-") == name or i.endswith(f"-{name}")]
    return short[0] if len(short) == 1 else None


@router.post("/v1/pipeline/dispatch")
async def dispatch(
    body: Dispatch,
    request: Request,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    """PIPELINE-DERIVE step 3: a task typed into a member's pane is a card of theirs, in progress. Owner or the team's lead."""
    if not truth.ON:
        raise HTTPException(
            404, detail={"code": "not_found", "message": "HUB_PIPELINE_TRUTH is off"}
        )
    if bool(body.card_id) == bool(body.title.strip()):
        raise HubError(422, "give a card id or a title for a new card, not both")
    state = request.app.state
    line = ""
    if body.review:
        return await _ask(db, state, ctx, body)
    if body.card_id:
        card, team = await pipeline._load(db, ctx, body.card_id)  # noqa: SLF001
        await cm.need_manage(db, ctx, team)
        task_id, who = body.card_id, card["assignee_id"]
        stage = pipeline.stage_of(card["state"], card["on_kind"] is not None)
        member = await _member(db, team["id"], body.to)
        # a card still to be done goes with the work: sent to another member it becomes theirs. A card in review sent to
        # another member asks for their review: they are named its reviewer and it stays its author's
        named = await reviews.named(db, task_id)
        reviewing = member in [r["reviewer_id"] for r in named]
        said = next((r for r in named if r["verdict"]), None)
        other = bool(member and member != who)
        if stage == "complete":
            line = "that card is complete: new commits on a branch bound to it reopen it"
        elif member and other and stage == "review":
            if reviewing:
                line = f"{member} is its reviewer; it stays {who}'s"
            elif said:  # naming another would wipe what was said
                line = f"it already has {said['reviewer_id']}'s {said['verdict']}: nobody new is named; it stays {who}'s"
            else:
                await pipeline.move_task(db, state, ctx, task_id, "review", reviewer=member)
                line = f"{member} is named its reviewer; it stays {who}'s"
        else:
            if member and other and not reviewing and stage in ("backlog", "in_progress"):
                await pipeline.reassign(db, state, ctx, task_id, member)
                line = f"that card was {who or 'nobody'}'s: it is {member}'s now"
                who = member
            if member and who and member != who:
                line = (
                    f"that card is {who}'s and stays so ({stage}); if the work moves to {member}: "
                    f"hub-card reassign {task_id} {member}"
                )
            elif stage == "blocked":
                line = "that card is blocked and stays blocked"
            elif stage == "backlog":
                await pipeline.move_task(db, state, ctx, task_id, "in_progress")
                stage = "in_progress"
    else:
        led = [body.team] if body.team else [
            r["id"]
            for r in await db.fetchall(
                "SELECT id FROM teams WHERE lead_agent_id=? AND status IN ('running','paused')",
                (ctx.agent_id,),
            )
        ]  # fmt: skip
        if len(led) != 1:
            raise HubError(422, "say which team (--team): you do not lead exactly one")
        team = await cm.visible_team(db, ctx, led[0])
        await cm.need_manage(db, ctx, team)
        who = await _member(db, team["id"], body.to)
        if who is None:
            raise HubError(422, f"no one member of {team['id']} is called {body.to}")
        made = await pipeline.add_task(
            db,
            state,
            ctx,
            team["id"],
            body.title,
            body.details,
            assignee=who,
            after=body.after or None,
        )
        task_id, line = made["id"], str(made.get("warning") or "")
        if body.after:  # it waits: opening it is the hub's job, when what it waits for is met
            line, stage = "it waits for that card and opens by itself", "blocked"
        else:
            await pipeline.move_task(db, state, ctx, task_id, "in_progress")
            stage = "in_progress"
    return {"task_id": task_id, "stage": stage, "assignee_id": who, "line": line}
