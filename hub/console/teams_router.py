"""Console routes for agent teams, directives and the team pipeline (docs/80-agent-teams.md §6, TASK-152).

Owner cookie + CSRF like the rest of the console; PRIVATE app only. All data comes from `request.app.state.teams`
(a `TeamsSource`): fixtures while the teams service (TASK-150) is not merged, an empty source otherwise. Nothing is invented for
a hub that has no teams. Free text is rendered autoescaped; JSON bodies are parsed defensively."""

from __future__ import annotations

import asyncio
import importlib
import json
import re
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from sse_starlette.sse import EventSourceResponse

from hub.auth.audit import audit
from hub.auth.deps import AuthContext, get_db
from hub.auth.limiter import client_ip
from hub.console import (
    home_next_router,
    loose,
    plan_meter,
    service,
    team_down,
    team_messages,
    timefmt,
)
from hub.console import teams_data as td
from hub.console.compress import Compressed
from hub.console.rules import pill_rows
from hub.dashboard import auth
from hub.dashboard.router import (
    SECURITY_HEADERS,
    _owner_or_redirect,
    _still_valid,
    do_assign,
    render,
)
from hub.delivery import plan
from hub.delivery import tasks as dtasks
from hub.gates import directive_fields
from hub.limits import get_limits
from hub.machines import service as machines
from hub.messages import attachments as atts
from hub.messages import service as messages
from hub.rooms.errors import HubError
from hub.teams import cloud_members, moves, pipeline, refusals, sleep, truth
from hub.teams.api import read_upload
from hub.teams.common import PRIORITIES, TITLE_MAX
from hub.teams.service import (
    MAX_MEMBERS,
)  # the wizard allows what the hub allows (it was a private 30 against the hub's 40)

router = APIRouter(
    prefix="/dashboard", tags=["teams"], include_in_schema=False, route_class=Compressed
)
SLUG = re.compile(r"^[a-z][a-z0-9-]{1,30}$")
ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,63}$")
# hub_teams.teardown names it so (ARCHIVE_PREFIX + date, -n when taken)
ARCHIVE_DIR = re.compile(r"charter kept in (\.agent-team\.archived-\d{8}(?:-\d{1,3})?)(?:;|$)")


def source(request: Request, ctx: AuthContext | None = None) -> td.TeamsSource:
    """A test or demo source on app.state.teams wins; Settings.teams_fixtures gives the demo data; otherwise the real service
    (hub/teams/*) bound to the signed-in owner, so every call goes through the service's own permission checks."""
    src = getattr(request.app.state, "teams", None)
    if src is not None:
        return src
    if getattr(request.app.state.settings, "teams_fixtures", False):
        src = request.app.state.teams = td.FixtureTeams()
        return src
    if ctx is None:
        return td.EmptyTeams()
    from hub.console.teams_db import DbTeams

    return DbTeams(get_db(request), request.app.state, ctx)


def _ok(v: str) -> str:
    if not ID.match(v or ""):
        raise HTTPException(404, detail={"code": "not_found", "message": "not found"})
    return v


async def chrome(request: Request, ctx: AuthContext, active: str) -> dict[str, Any]:
    bar = await service.status_bar(get_db(request), request.app.state, ctx.agent_id)
    return {
        "bar": bar,
        "paused": bar["paused"],
        "mode_rows": await pill_rows(request, get_db(request)),
        "active": active,
        "src": source(request, ctx),
    }


def _err(msg: str, status: int = 422) -> HTMLResponse:
    return HTMLResponse(
        f'<p class="err" role="alert">{_esc(msg)}</p>', status_code=status, headers=SECURITY_HEADERS
    )


async def _accounts(request: Request) -> list[dict[str, Any]]:
    """TEAM-ACCOUNT: the Claude accounts a team can run on (HUB_PLAN_ACCOUNTS), the window it opens in on the Mini, and how much
    of the account's 5-hour window is used, when that is known."""
    state = request.app.state
    zone = ZoneInfo(timefmt.zone_of(state.settings))
    used = {m["account"]: m for m in await plan_meter.meters(get_db(request), state, zone)}
    out = []
    for entry in state.settings.plan_accounts:
        label, _, name = entry.partition("=")
        label = label.strip()
        meter = used.get(label) or {}
        five = None if meter.get("stale") else meter.get("five")
        out.append(
            {
                "id": label,
                "name": name.strip() or label,
                "app": "Ghostty" if label == "main" else "Terminal",
                "used": round(five["used_pct"]) if five else None,
            }
        )
    return out


def _esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


# ---------------------------------------------------------------- live updates (SSE, no polling)
@router.get("/teams/stream")
async def stream(request: Request, ctx: AuthContext = Depends(auth.owner)) -> EventSourceResponse:
    src = source(request, ctx)
    q = src.bus.subscribe()
    db = get_db(request)

    async def events() -> AsyncIterator[dict[str, str]]:
        try:
            yield {"event": "hello", "data": "{}"}
            while True:
                try:
                    ev = await asyncio.wait_for(q.get(), 25)
                except TimeoutError:
                    if not await _still_valid(db, ctx.token_id, ctx.agent_id):
                        return
                    continue
                yield {"event": "ev", "data": json.dumps(ev)}
        finally:
            src.bus.unsubscribe(q)

    return EventSourceResponse(events(), ping=15, headers=SECURITY_HEADERS)


# ---------------------------------------------------------------- Agents tab: teams grid, team overview, wizard
@router.get("/fragments/teams-grid", response_class=HTMLResponse)
async def teams_grid(request: Request, ctx: AuthContext = Depends(auth.owner)) -> HTMLResponse:
    src = source(request, ctx)
    return render(request, "console/teams/_grid.html", teams=await src.teams(), src=src)


@router.get("/agents/teams/new", response_class=HTMLResponse)
async def wizard(request: Request, ctx: AuthContext = Depends(auth.owner)) -> HTMLResponse:
    src = source(request, ctx)
    return render(
        request,
        "console/teams/_wizard.html",
        src=src,
        td=td,
        colors=td.COLORS,
        hosts=await src.hosts(),
        accounts=await _accounts(request),
        templates=td.TEMPLATES,
        policies=td.POLICY_DEFAULTS,
        templates_json=json.dumps({k: v[1] for k, v in td.TEMPLATES.items()}),
        max_members=MAX_MEMBERS,
        purpose_words=PURPOSE_WORDS,
    )


@router.get("/agents/teams/dirs", response_class=HTMLResponse)
async def wizard_dirs(
    request: Request, host: str = "", ctx: AuthContext = Depends(auth.owner)
) -> HTMLResponse:
    """The directory choices for the wizard: new folder under ~/dev named after the team, or an existing folder (listed from this
    machine, names only, never hidden or linked entries). A host other than this machine offers only the typed defaults."""
    home = Path.home()
    base = home / "dev"
    opts = ["~/dev/"]
    if host in ("", machines.OWN) and base.is_dir():
        try:
            names = sorted(
                p.name
                for p in base.iterdir()
                if not p.name.startswith(".")
                and p.is_dir()
                and not p.is_symlink()
                and ID.match(p.name)
            )
        except OSError:
            names = []
        opts += [f"~/dev/{n}" for n in names[:60]]
    opts.append("~/Jarvis/teams/")
    labels = {
        "~/dev/": "~/dev/ (new folder named after the team)",
        "~/Jarvis/teams/": "~/Jarvis/teams/ (new folder)",
    }
    return HTMLResponse(
        "".join(f'<option value="{_esc(o)}">{_esc(labels.get(o, o))}</option>' for o in opts),
        headers=SECURITY_HEADERS,
    )


PURPOSE_WORDS = 3  # "Tests", "New team": a purpose of a word or two tells the members nothing


def _first_job(job: str, done: str) -> dict[str, str] | None:
    """What he typed under "First job": its first line is the title (cut at a word), all of it the details when there is more."""
    job = job.strip()
    if not job:
        return None
    line = " ".join(job.splitlines()[0].split())
    title = line
    if len(line) > TITLE_MAX:
        title = line[: TITLE_MAX - 1].rsplit(" ", 1)[0].rstrip(" ,;:.") + "…"
    out = {"title": title, "definition_of_done": done.strip()}
    return out if title == job else {**out, "details": job}


@router.post("/agents/teams", response_class=HTMLResponse)
async def create_team(
    request: Request,
    slug: str = Form("", max_length=40),
    name: str = Form("", max_length=80),
    color: str = Form("", max_length=12),
    purpose: str = Form("", max_length=600),
    focus: str = Form("", max_length=200),
    host: str = Form("", max_length=12),
    home_dir: str = Form("", max_length=140),
    members: str = Form("[]", max_length=20000),
    policies: str = Form("{}", max_length=4000),
    first_job: str = Form("", max_length=4000),
    first_done: str = Form("", max_length=1000),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    auth.check_csrf(request)
    src = source(request, ctx)
    if not src.writable:
        return _err("The teams service is not available on this hub yet.", 503)
    # every member reads the purpose at each start: without one a team guesses what it is for
    if len(purpose.split()) < PURPOSE_WORDS:
        return _err("Say in a few words what this team is for: its members read it at every start.")
    job = _first_job(first_job, first_done)
    if job and not job["definition_of_done"]:
        return _err("Say when the first job is done.")
    try:
        ms = json.loads(members)
        pol = json.loads(policies)
        known = [a["id"] for a in await _accounts(request)]
        if not isinstance(ms, list) or not isinstance(pol, dict) or len(ms) > MAX_MEMBERS:
            raise ValueError
        ms = [
            {
                "role_title": str(m.get("role_title", ""))[:40] or "Member",
                "role_key": str(m.get("role_key", "custom"))
                if str(m.get("role_key", ""))
                in ("lead", "manager", "engineer", "reviewer", "researcher", "custom")
                else "custom",
                "parent": m.get("parent"),
                "model": m.get("model"),
                "effort": m.get("effort", "high") if m.get("effort") in td.EFFORTS else "high",
            }
            for m in ms
            if isinstance(m, dict)
        ]
    except (ValueError, TypeError, AttributeError):
        return _err("The hierarchy could not be read: reload the wizard.")
    if pol.get("claude_account", "main") not in ("main", *known):
        return _err("That Claude account is not set up on this hub.")
    try:
        run = await src.create_team(
            {
                "slug": slug,
                "name": name.strip() or slug,
                "color": color,
                "purpose": purpose,
                "focus": focus,
                "host": host,
                "home_dir": home_dir,
                "members": ms,
                "policies": {k: str(v)[:40] for k, v in pol.items()},
                "first_job": job,
            }
        )
    except td.TeamsError as e:
        return _err(str(e))
    return render(request, "console/teams/_progress.html", run=run, team_id=slug)


@router.get("/agents/teams/runs/{run_id}/stream")
async def run_stream(
    run_id: str, request: Request, ctx: AuthContext = Depends(auth.owner)
) -> EventSourceResponse:
    src = source(request, ctx)
    gen = await src.run_events(_ok(run_id)) if src.writable else None
    if gen is None:
        raise HTTPException(404, detail={"code": "not_found", "message": "no such run"})

    async def events() -> AsyncIterator[dict[str, str]]:
        async for run in gen:
            yield {"event": "run", "data": json.dumps(run)}

    return EventSourceResponse(events(), ping=15, headers=SECURITY_HEADERS)


@router.get("/agents/teams/{tid}", response_class=HTMLResponse)
async def team_overview(tid: str, request: Request) -> Response:
    got = await _owner_or_redirect(request)
    if isinstance(got, Response):
        return got
    ctx = got
    src = source(request, ctx)
    team = await _controls(src, _ok(tid), request)
    no_five_hour = False  # the 95 % pause cannot work without that figure
    if request.app.state.settings.quota_aware:
        usage = await plan.usage(get_db(request), team["account"])
        no_five_hour = "five_hour" in usage["not_reported"]
    return render(
        request,
        "console/teams/overview.html",
        team=team,
        td=td,
        no_five_hour=no_five_hour,
        cloud_on=cloud_members.ON,
        **await chrome(request, got, "agents"),
    )


def _archived_files(steps: list[dict[str, Any]]) -> dict[str, Any]:
    """From the archive run's steps, as the host reported them: the folder the charter moved to (`folder`, only the exact name
    the teardown writes), and whether the team's directory went to the Trash. No steps: the hub archived its records only."""
    done = {s["step"]: s["detail"] for s in steps if s["state"] == "ok"}
    kept = ARCHIVE_DIR.match(done.get("charter", ""))
    return {
        "by_host": bool(steps),
        "folder": kept[1] if kept else "",
        "trashed": done.get("delete", "").startswith("moved "),
    }


@router.get("/fragments/teams/{tid}/hierarchy", response_class=HTMLResponse)
async def hierarchy(
    tid: str, request: Request, ctx: AuthContext = Depends(auth.owner)
) -> HTMLResponse:
    team = await source(request, ctx).team(_ok(tid))
    if team is None:
        raise HTTPException(404, detail={"code": "not_found", "message": "no such team"})
    if team["status"] == "archived":  # no members to draw: say so, and where its files went
        ran = await _controls(source(request, ctx), team["id"], request)
        return render(
            request,
            "console/teams/_archived.html",
            team=team,
            **_archived_files(ran.get("steps") or []),
        )
    ms = (team or {}).get("members", [])
    at = {m["agent_id"]: i for i, m in enumerate(ms)}
    tree = [
        {
            "id": m["agent_id"],
            "title": m.get("role_title") or "",
            "role_title": m.get("short") or m.get("name") or m.get("role_title") or m["agent_id"],
            "model": m.get("model") or "sonnet",
            "status": m.get("status") or "offline",
            "parent": at.get(m.get("parent_agent_id")),
            "lead": m["agent_id"] == team["lead_agent_id"],
            "url": f"/dashboard/agents/teams/{tid}/members/{quote(m['agent_id'])}",
        }
        for m in ms
    ]
    return render(
        request,
        "console/teams/_hierarchy.html",
        team=team,
        tree_json=json.dumps(tree),
        retired=[] if team.get("mode") == "adopted" else await moves.retired(get_db(request), tid),
    )


# ---------------------------------------------------------------- members of an existing team (TEAM-MEMBERS-UI)
MEMBER_ROLES = ("engineer", "reviewer", "researcher", "manager", "custom")
MEMBER_MODELS = ("fable", "opus", "sonnet", "haiku")
MEMBER_EFFORTS = ("low", "medium", "high", "xhigh", "max")
MEMBER_MODES = ("below", "beside", "above", "edit")


async def _member_team(
    request: Request, tid: str, node: str, ctx: AuthContext
) -> tuple[Any, dict[str, Any], dict[str, Any]]:
    """(the real service, the team, the member `node` of it) or 404."""
    src: Any = source(request, ctx)
    team = await src.team(_ok(tid)) if hasattr(src, "add_member") else None
    me = next((m for m in (team or {}).get("members", []) if m["agent_id"] == node), None)
    if team is None or me is None or team["status"] == "archived":
        raise HTTPException(404, detail={"code": "not_found", "message": "no such member"})
    return src, team, me


def _below(members: list[dict[str, Any]], root: str) -> set[str]:
    """`root` and everyone under it: nobody there can become its parent."""
    out = {root}
    while more := {m["agent_id"] for m in members if m.get("parent_agent_id") in out} - out:
        out |= more
    return out


@router.get("/agents/teams/{tid}/member", response_class=HTMLResponse)
async def member_form(
    tid: str,
    request: Request,
    node: str = Query(max_length=64),
    mode: str = Query(default="below", max_length=10),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    _, team, me = await _member_team(request, tid, node, ctx)
    mode = mode if mode in MEMBER_MODES else "below"
    members = team["members"]
    lead = me["agent_id"] == team["lead_agent_id"]
    parent = me["agent_id"] if mode == "below" else me.get("parent_agent_id")
    excluded = _below(members, me["agent_id"]) if mode == "edit" else set()
    return render(
        request,
        "console/teams/_member_form.html",
        team=team,
        me=me,
        mode=mode,
        lead=lead,
        parent=parent,
        parents=[m for m in members if m["agent_id"] not in excluded],
        roles=MEMBER_ROLES,
        models=MEMBER_MODELS,
        efforts=MEMBER_EFFORTS,
    )


@router.post("/agents/teams/{tid}/member/save", response_class=HTMLResponse)
async def member_save(
    tid: str,
    request: Request,
    node: str = Form(default="", max_length=64),
    mode: str = Form(default="", max_length=10),
    name: str = Form(default="", max_length=80),
    role: str = Form(default="", max_length=20),
    model: str = Form(default="", max_length=80),
    effort: str = Form(default="", max_length=10),
    parent: str = Form(default="", max_length=64),
    ctx: AuthContext = Depends(auth.owner),
) -> Response:
    auth.check_csrf(request)
    src, team, me = await _member_team(request, tid, node, ctx)
    name, effort = " ".join(name.split()), effort or ""
    lead = me["agent_id"] == team["lead_agent_id"]
    if mode not in MEMBER_MODES:
        return _err("Nothing changed: unknown action.")
    if not name:
        return _err("Give the agent a name.")
    try:
        if mode == "edit":
            wanted: dict[str, Any] = {
                "role_title": name,
                "model": model or me["model"],
                "effort": effort or None,
            }
            if not lead:
                wanted |= {"role_key": role, "parent_agent_id": parent}
            changed = {k: v for k, v in wanted.items() if v != me.get(k)}
            if not changed:
                return _err("Nothing changed.")
            await src.update_member(tid, me["agent_id"], changed)
        else:
            if mode != "below" and lead:
                return _err("The lead stays at the top: add the new agent under it.")
            new = await src.add_member(
                tid,
                {
                    "role_title": name,
                    "role_key": role,
                    "model": model,
                    "effort": effort or None,
                    "parent_agent_id": me.get("parent_agent_id") if mode == "above" else parent,
                },
            )
            if mode == "above":
                try:
                    await src.update_member(tid, me["agent_id"], {"parent_agent_id": new})
                except td.TeamsError as e:
                    return _err(
                        f"{name} was added, but {me['name']} could not be moved under it: {e}"
                    )
    except td.Busy as e:
        return _err(str(e), 409)
    except td.TeamsError as e:
        return _err(str(e))
    return JSONResponse({"ok": True}, headers=SECURITY_HEADERS)


async def _cloud_team(request: Request, tid: str, ctx: AuthContext) -> tuple[Any, dict[str, Any]]:
    src: Any = source(request, ctx)
    team = await src.team(_ok(tid)) if cloud_members.ON and hasattr(src, "add_member") else None
    if team is None or team["status"] == "archived":
        raise HTTPException(404, detail={"code": "not_found", "message": "no such page"})
    return src, team


@router.get("/agents/teams/{tid}/cloud", response_class=HTMLResponse)
async def cloud_form(
    tid: str, request: Request, ctx: AuthContext = Depends(auth.owner)
) -> HTMLResponse:
    """CLOUD-MEMBERS: Ayman's own press is what makes a cloud chat a member."""
    _, team = await _cloud_team(request, tid, ctx)
    return render(
        request,
        "console/teams/_cloud_form.html",
        team=team,
        chats=await cloud_members.offered(get_db(request)),
        models=MEMBER_MODELS,
    )


@router.post("/agents/teams/{tid}/cloud/add", response_class=HTMLResponse)
async def cloud_add(
    tid: str,
    request: Request,
    chat: str = Form(default="", max_length=64),
    name: str = Form(default="", max_length=80),
    model: str = Form(default="", max_length=80),
    parent: str = Form(default="", max_length=64),
    ctx: AuthContext = Depends(auth.owner),
) -> Response:
    auth.check_csrf(request)
    src, team = await _cloud_team(request, tid, ctx)
    name = " ".join(name.split())
    one = next((x for x in await cloud_members.offered(get_db(request)) if x["id"] == chat), None)
    if one is None:
        return _err("Pick a cloud chat that is in no team.")
    if one["tasks"] == "none":
        return _err(
            "Not added: its connection has no right to tasks. Connect that app again, tick “tasks” when you approve it, then add it here."
        )
    if not name:
        return _err("Give it a name.")
    spec = {"agent_id": chat, "role_title": name, "role_key": "engineer", "model": model}
    try:
        await src.add_member(tid, spec | {"parent_agent_id": parent})
    except td.Busy as e:
        return _err(str(e), 409)
    except td.TeamsError as e:
        return _err(str(e))
    await cloud_members.give_tasks(get_db(request), ctx, chat)  # his press, this one chat
    return JSONResponse({"ok": True}, headers=SECURITY_HEADERS)


@router.post("/agents/teams/{tid}/member/wake")
async def member_wake(
    tid: str,
    request: Request,
    node: str = Query(max_length=64),
    ctx: AuthContext = Depends(auth.owner),
) -> Response:
    """RM-6: open a sleeping member. Its host does it at its next look."""
    auth.check_csrf(request)
    _, _, me = await _member_team(request, tid, node, ctx)
    if not await sleep.ask_wake(get_db(request), me["agent_id"], ctx.agent_id):
        return _err("It is not asleep.", 409)
    return JSONResponse(
        {"ok": True, "note": "Opening: this takes a few seconds."}, headers=SECURITY_HEADERS
    )


@router.get("/agents/teams/{tid}/member/remove", response_class=HTMLResponse)
async def member_remove_sheet(
    tid: str,
    request: Request,
    node: str = Query(max_length=64),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    _, team, me = await _member_team(request, tid, node, ctx)
    boss = next((m for m in team["members"] if m["agent_id"] == me.get("parent_agent_id")), None)
    return render(
        request,
        "console/teams/_member_remove.html",
        team=team,
        me=me,
        boss=boss,
        lead=me["agent_id"] == team["lead_agent_id"],
        reports=sum(1 for m in team["members"] if m.get("parent_agent_id") == me["agent_id"]),
        observed=team.get("mode") == "adopted" and not me.get("managed"),
    )


@router.post("/agents/teams/{tid}/member/remove", response_class=HTMLResponse)
async def member_remove(
    tid: str,
    request: Request,
    node: str = Form(default="", max_length=64),
    confirm: str = Form(default="", max_length=5),
    ctx: AuthContext = Depends(auth.owner),
) -> Response:
    auth.check_csrf(request)
    src, _, me = await _member_team(request, tid, node, ctx)
    if confirm != "yes":
        return _err("Nothing changed: confirm it in the sheet first.")
    try:
        await src.remove_member(tid, me["agent_id"])
    except td.Busy as e:
        return _err(str(e), 409)
    except td.TeamsError as e:
        return _err(str(e))
    return JSONResponse({"ok": True}, headers=SECURITY_HEADERS)


@router.get("/agents/teams/{tid}/remove", response_class=HTMLResponse)
async def team_remove_sheet(
    tid: str,
    request: Request,
    kind: str = Query(default="archive"),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    """The confirm sheet: what archiving (or deleting) this team will do, in words, before anything happens."""
    src: Any = source(request, ctx)  # only the real service can remove a team
    team = await src.team(_ok(tid))
    if team is None or not hasattr(src, "remove_team"):
        raise HTTPException(404, detail={"code": "not_found", "message": "no such team"})
    host_run = await src.host_removal(tid)
    hosted = []
    if team.get("mode") == "adopted":  # its host only stops what was added from the console
        hosted = [m["name"] for m in team["members"] if m.get("managed")]
        host_run = False
    return render(
        request,
        "console/teams/_remove.html",
        team=team,
        delete=kind == "delete" and host_run,
        host_run=host_run,
        hosted=hosted,
    )


@router.post("/agents/teams/{tid}/remove", response_class=HTMLResponse)
async def team_remove(
    tid: str,
    request: Request,
    kind: str = Form(default="", max_length=10),
    confirm: str = Form(default="", max_length=5),
    typed: str = Form(default="", max_length=200),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    auth.check_csrf(request)
    src: Any = source(request, ctx)
    if not hasattr(src, "remove_team"):
        return _err("The teams service is not available on this hub yet.", 503)
    team = await src.team(_ok(tid))
    if team is None:
        return _err("No such team.", 404)
    if kind not in ("archive", "delete") or confirm != "yes":
        return _err("Nothing changed: confirm it in the sheet first.")
    if kind == "delete" and typed.strip() != str(team["name"]).strip():
        return _err("Nothing changed: type the team's name exactly as shown.")
    try:
        await src.remove_team(tid, kind == "delete")
    except td.Busy as e:
        return _err(str(e), 409)
    except td.TeamsError as e:
        return _err(str(e))
    return render(request, "console/teams/_controls.html", team=await _controls(src, tid, request))


async def _moved(request: Request, does: Any) -> Response:
    try:
        await does(get_db(request), request.app.state)
    except HubError as e:
        return _err(str(e.detail), e.status_code)
    return JSONResponse({"ok": True}, headers=SECURITY_HEADERS)


@router.post("/agents/teams/{tid}/member/move", response_class=HTMLResponse)
async def member_move(
    tid: str,
    request: Request,
    node: str = Form(default="", max_length=64),
    to: str = Form(default="", max_length=64),
    parent: str = Form(default="", max_length=64),
    ctx: AuthContext = Depends(auth.owner),
) -> Response:
    """To another team, with its name, messages and history."""
    auth.check_csrf(request)
    return await _moved(
        request,
        lambda db, state: moves.move_member(
            db, state, ctx, _ok(tid), _ok(node), _ok(to), parent or None
        ),
    )


@router.post("/agents/teams/{tid}/member/back", response_class=HTMLResponse)
async def member_back(
    tid: str,
    request: Request,
    node: str = Form(default="", max_length=64),
    ctx: AuthContext = Depends(auth.owner),
) -> Response:
    auth.check_csrf(request)
    return await _moved(
        request,
        lambda db, state: moves.bring_back_member(db, state, ctx, _ok(tid), _ok(node)),
    )


@router.post("/agents/teams/{tid}/back", response_class=HTMLResponse)
async def team_back(tid: str, request: Request, ctx: AuthContext = Depends(auth.owner)) -> Response:
    auth.check_csrf(request)
    return await _moved(request, lambda db, state: moves.bring_back_team(db, state, ctx, _ok(tid)))


@router.post("/agents/teams/{tid}/member/{action}", response_class=HTMLResponse)
async def member_action(
    tid: str,
    action: str,
    request: Request,
    node: str = Query(max_length=64),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    """TEAMS-MEMBER-STOP: stop or resume ONE member from its card; the answer is the team's controls, which follow the run."""
    auth.check_csrf(request)
    if action not in ("stop", "resume"):
        raise HTTPException(404, detail={"code": "not_found", "message": "no such action"})
    src, _, me = await _member_team(request, tid, node, ctx)
    try:
        await src.member_action(_ok(tid), me["agent_id"], action)
    except td.Busy as e:
        return _err(str(e), 409)
    except td.TeamsError as e:
        return _err(str(e))
    return render(request, "console/teams/_controls.html", team=await _controls(src, tid, request))


@router.post("/agents/teams/{tid}/account", response_class=HTMLResponse)
async def team_account(
    tid: str,
    request: Request,
    to: str = Query(max_length=40),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    """TEAM-ACCOUNT: a stopped team runs on another Claude account from its next start."""
    auth.check_csrf(request)
    src: Any = source(request, ctx)
    if not hasattr(src, "set_account"):
        return _err("The teams service is not available on this hub yet.", 503)
    if to not in [a["id"] for a in await _accounts(request)]:
        return _err("That Claude account is not set up on this hub.")
    try:
        await src.set_account(_ok(tid), to)
    except td.Busy as e:
        return _err(str(e), 409)
    except td.TeamsError as e:
        return _err(str(e))
    return render(request, "console/teams/_controls.html", team=await _controls(src, tid, request))


@router.post("/agents/teams/{tid}/{action}", response_class=HTMLResponse)
async def team_action(
    tid: str, action: str, request: Request, ctx: AuthContext = Depends(auth.owner)
) -> HTMLResponse:
    auth.check_csrf(request)
    src = source(request, ctx)
    if not src.writable:
        return _err("The teams service is not available on this hub yet.", 503)
    try:
        await src.set_team_status(_ok(tid), action)
    except td.Busy as e:
        return _err(str(e), 409)
    except td.TeamsError as e:
        return _err(str(e))
    return render(request, "console/teams/_controls.html", team=await _controls(src, tid, request))


@router.post("/work/teams/{tid}/focus", response_class=HTMLResponse)
async def team_focus(
    tid: str,
    request: Request,
    focus: str = Form("", max_length=500),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    """NIGHT-2 A5: the focus was typed once in the New team wizard and nothing could change it."""
    auth.check_csrf(request)
    src = source(request, ctx)
    error = "" if src.writable else "The teams service is not available on this hub yet."
    if not error:
        try:
            await src.set_focus(_ok(tid), focus.strip())
        except td.TeamsError as e:
            error = str(e)
    team = await src.team(_ok(tid))
    if team is None:
        raise HTTPException(404, detail={"code": "not_found", "message": "no such team"})
    return render(
        request, "console/teams/_focus.html", team=team, error=error, typed=focus if error else None
    )


async def _controls(src: Any, tid: str, request: Request) -> dict[str, Any]:
    read = getattr(src, "controls", None)  # a demo source has no runs
    team = await (read(tid) if read else src.team(tid))
    if team is None:
        raise HTTPException(404, detail={"code": "not_found", "message": "no such team"})
    team["asleep"] = team_down.asleep_machine(team)
    # an adopted team runs on the profile it had: not ours to name or change
    team["accounts"] = [] if team.get("mode") == "adopted" else await _accounts(request)
    team["account"] = (team.get("policies") or {}).get("claude_account") or "main"
    return team


@router.get("/fragments/teams/{tid}/controls", response_class=HTMLResponse)
async def team_controls(
    tid: str, request: Request, ctx: AuthContext = Depends(auth.owner)
) -> HTMLResponse:
    team = await _controls(source(request, ctx), _ok(tid), request)
    return render(request, "console/teams/_controls.html", team=team)


# ---------------------------------------------------------------- Work tab: directives
@router.get("/work", response_class=HTMLResponse)
async def directives_page(request: Request) -> Response:
    got = await _owner_or_redirect(request)
    if isinstance(got, Response):
        return got
    ctx = got
    src = source(request, ctx)
    await loose.visit(get_db(request), ctx.agent_id)  # NEW-SINCE: before its stacks are fetched
    return render(
        request,
        "console/teams/directives.html",
        teams=await src.teams(),
        rows=await src.directives(status="active", team="", agent="", q=""),
        assignable=await src.assignable(),
        **await home_next_router.work_context(request, ctx),
        **await chrome(request, got, "work"),
    )


@router.get("/fragments/directives", response_class=HTMLResponse)
async def directive_rows(
    request: Request,
    status: str = "active",
    team: str = "",
    agent: str = "",
    q: str = "",
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    if status not in ("active", "completed", "archived", "all"):
        status = "active"
    src = source(request, ctx)
    rows = await src.directives(
        status=status,
        team=team if ID.match(team) else "",
        agent=agent if ID.match(agent) else "",
        q=q[:80],
    )
    return render(request, "console/teams/_directive_rows.html", rows=rows, status=status)


@router.get("/fragments/loose-tasks", response_class=HTMLResponse)
async def loose_tasks_fragment(
    request: Request,
    stage: str = "",
    view: str = "list",
    tests: str = "",
    team: str = "",
    fold: str = "1",
    older: str = "",
    project: str = "",
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    """Every team's tasks and the tasks of no team: a 5-column board (stacks per team, stale ones folded) or a table, team and status
    chips with counts, test tasks hidden unless toggled (TASK-189)."""
    v = await loose.loose_tasks(
        get_db(request),
        stage=stage,
        show_tests=tests == "1",
        view=view,
        team=team,
        fold=fold != "0",
        since=await loose.new_since(get_db(request), ctx.agent_id),
        older=older == "1",
        project=project[:64],
    )
    return render(request, "console/teams/_loose_tasks.html", v=v, td=td)


async def _task_panel(
    request: Request, ctx: AuthContext, task_id: str, tid: str = "", pipeline_only: bool = False
) -> HTMLResponse:
    """WORK-PROJECTS: the one task panel. The pipeline's row knows any task (with no team too); the source adds what the team's
    records say (reviews, blocker, timeline)."""
    src = source(request, ctx)
    rich = await src.task(task_id)
    row = await loose.loose_task(get_db(request), task_id)
    # the Work pipeline does not list an archived team's tasks, so its drawer does not open one
    if (row is None and (pipeline_only or rich is None)) or (
        tid and (rich or {}).get("team_id") not in (None, tid)
    ):
        raise HTTPException(404, detail={"code": "not_found", "message": "no such task"})
    t = {**(rich or {}), **(row or {})}
    team_id = t.get("team_id")
    team = await src.team(team_id) if team_id and t.get("stage") != "complete" else None
    moves = [m for m in (row or {}).get("moves", "").split(",") if m]
    loose_edit = await _loose_controls(request, ctx, src, row) if row and not team_id else {}
    edit = _setters() is not None and row is not None and t.get("stage") != "complete"
    outside: list[
        tuple[str, str]
    ] = []  # who else can get a team's card: it is then posted again for them
    if edit and team and (row or {}).get("state") in ("submitted", "working"):
        inside = {m["agent_id"] for m in team["members"]}
        outside = [p for p in await _people(src) if p[0] not in inside]
    projects = await loose.open_projects(get_db(request)) if edit else []
    files = (await atts.attach(get_db(request), [{"id": task_id}]))[0]["attachments"]
    refused = await refusals.on_card(get_db(request), request.app.state, ctx, task_id)
    return render(
        request,
        "console/teams/_task_panel.html",
        t=t,
        td=td,
        team=team,
        moves=moves,
        edit=edit,
        projects=projects,
        loose_edit=loose_edit,
        outside=outside,
        files=files,
        refused=refused,
        prioritize=row is not None and t.get("stage") != "complete",
        priorities=PRIORITIES,
    )


# a task of no team: the states his own update of it may set (hub/delivery/tasks.py TRANSITIONS), in the words of the panel
STATUS_WORDS = {
    "completed": "Done",
    "working": "In progress",
    "review": "Review",
    "failed": "Failed",
    "canceled": "Canceled",
}


async def _loose_controls(
    request: Request, ctx: AuthContext, src: Any, row: dict[str, Any]
) -> dict[str, Any]:
    """Status and who of a task of no team, each only where its service would take it; `why` says in one line what is left out."""
    db, state = get_db(request), row["state"]
    if state in dtasks.FINISHED:
        return {}
    if not await db.fetchone(
        "SELECT 1 FROM messages m JOIN members mem ON mem.room_id=m.room_id AND mem.agent_id=? WHERE m.id=?",
        (ctx.agent_id, row["id"]),
    ):
        return {
            "why": "You are not in the conversation this task was posted to, so it cannot be changed here."
        }
    allowed = dtasks.TRANSITIONS.get(state, frozenset())
    out: dict[str, Any] = {"status": [(k, v) for k, v in STATUS_WORDS.items() if k in allowed]}
    if state == "submitted":
        out["why"] = "Nobody has taken it up yet, so it can only be canceled: not marked done."
    if (w2 := _setters()) is not None and hasattr(w2, "set_task_holder"):
        if state in ("submitted", "working"):
            out["who"] = await _people(src)
        else:
            out["why"] = "It waits on a review or an answer, so who has it cannot change now."
    return out


async def _people(src: Any) -> list[tuple[str, str]]:
    """Everybody a task can be given to by name: him first."""
    agents = (await src.assignable())["agents"]
    return [("ayman", "Ayman")] + [(a["id"], a["name"]) for a in agents if a["id"] != "ayman"]


def _setters() -> Any:
    """WORK-PROJECTS W2's set_task_project / set_task_due; None until that module is there (project and deadline then only show)."""
    try:
        return importlib.import_module("hub.teams.project_tasks")
    except ModuleNotFoundError as e:
        if e.name != "hub.teams.project_tasks":
            raise
        return None


async def _set_on_task(
    request: Request, ctx: AuthContext, task_id: str, name: str, value: str | None
) -> Response:
    auth.check_csrf(request)
    if (w2 := _setters()) is None:
        return _err("Changing this is not available on this hub yet.", 503)
    try:
        got = await getattr(w2, name)(get_db(request), request.app.state, ctx, _ok(task_id), value)
    except HubError as e:
        said = e.detail.get("message") if isinstance(e.detail, dict) else e.detail
        return _err(str(said), e.status_code)
    # a task that changes teams is posted again there: the panel goes on with the new one
    new = str(got.get("id") or "")
    return JSONResponse(
        {"ok": True, "note": str(got.get("note") or ""), "moved_to": new if new != task_id else ""},
        headers=SECURITY_HEADERS,
    )


@router.post("/work/tasks/{task_id}/project")
async def task_set_project(
    task_id: str,
    request: Request,
    project_id: str = Form(default="", max_length=64),
    ctx: AuthContext = Depends(auth.owner),
) -> Response:
    return await _set_on_task(request, ctx, task_id, "set_task_project", project_id or None)


@router.post("/work/tasks/{task_id}/priority")
async def task_set_priority(
    task_id: str,
    request: Request,
    priority: str = Form(default="", max_length=10),
    ctx: AuthContext = Depends(auth.owner),
) -> Response:
    auth.check_csrf(request)
    db = get_db(request)
    try:
        await pipeline.set_priority(db, request.app.state, ctx, _ok(task_id), priority)
    except HubError as e:
        said = e.detail.get("message") if isinstance(e.detail, dict) else e.detail
        return _err(str(said), e.status_code)
    return JSONResponse({"ok": True}, headers=SECURITY_HEADERS)


@router.post("/work/tasks/{task_id}/another-model")
async def task_another_model(
    task_id: str, request: Request, ctx: AuthContext = Depends(auth.owner)
) -> Response:
    """Item 41: Ayman's press "Give it to another model" on a card the model refused."""
    auth.check_csrf(request)
    try:
        await refusals.give(get_db(request), request.app.state, ctx, _ok(task_id))
    except HubError as e:
        said = e.detail.get("message") if isinstance(e.detail, dict) else e.detail
        return _err(str(said), e.status_code)
    return JSONResponse({"ok": True}, headers=SECURITY_HEADERS)


@router.post("/work/tasks/{task_id}/status")
async def task_set_status(
    task_id: str,
    request: Request,
    state: str = Form(default="", max_length=20),
    ctx: AuthContext = Depends(auth.owner),
) -> Response:
    """A task of no team (a team's task is moved by its pipeline's rules)."""
    auth.check_csrf(request)
    db, app = get_db(request), request.app.state
    r = await db.fetchone("SELECT team_id FROM tasks WHERE message_id=?", (_ok(task_id),))
    if r is None or r["team_id"] is not None or state not in STATUS_WORDS:
        return _err("That change is not possible here.", 409)
    try:
        await dtasks.update_task(db, ctx, task_id, state, None, None, get_limits(app), app.notifier)
    except HTTPException as e:
        said = e.detail.get("message") if isinstance(e.detail, dict) else e.detail
        return _err(str(said), e.status_code)
    return JSONResponse({"ok": True}, headers=SECURITY_HEADERS)


@router.post("/work/tasks/{task_id}/holder")
async def task_set_holder(
    task_id: str,
    request: Request,
    agent_id: str = Form(default="", max_length=64),
    ctx: AuthContext = Depends(auth.owner),
) -> Response:
    return await _set_on_task(request, ctx, task_id, "set_task_holder", agent_id)


@router.post("/work/tasks/{task_id}/due")
async def task_set_due(
    task_id: str,
    request: Request,
    due_at: str = Form(default="", max_length=40),
    ctx: AuthContext = Depends(auth.owner),
) -> Response:
    auth.check_csrf(request)
    r = await get_db(request).fetchone(
        "SELECT due_at FROM tasks WHERE message_id=?", (_ok(task_id),)
    )
    # the field holds the day it is where he is: saved as it was shown, the stored instant (perhaps with a time) stays
    if r and due_at and due_at == timefmt.ymd(r["due_at"]):
        return JSONResponse({"ok": True, "note": "", "moved_to": ""}, headers=SECURITY_HEADERS)
    return await _set_on_task(request, ctx, task_id, "set_task_due", due_at or None)


@router.get("/work/loose/{task_id}", response_class=HTMLResponse)
async def loose_task_drawer(
    request: Request, task_id: str, ctx: AuthContext = Depends(auth.owner)
) -> HTMLResponse:
    """A card or row of the Work pipeline."""
    return await _task_panel(request, ctx, _ok(task_id), pipeline_only=True)


@router.post("/work/loose/{task_id}/assign")
async def loose_task_assign(
    request: Request,
    task_id: str,
    agent_id: str = Form(default="", max_length=64),
    ctx: AuthContext = Depends(auth.owner),
) -> Response:
    """Ask an idle agent of its room to take a task that waits."""
    auth.check_csrf(request)
    try:
        await do_assign(request, ctx, task_id, agent_id)
    except HTTPException as e:
        said = e.detail.get("message") if isinstance(e.detail, dict) else e.detail
        return _err(str(said), e.status_code)
    return JSONResponse({"ok": True}, headers=SECURITY_HEADERS)


@router.get("/fragments/teams-health", response_class=HTMLResponse)
async def teams_health(request: Request, ctx: AuthContext = Depends(auth.owner)) -> HTMLResponse:
    src = source(request, ctx)
    return render(request, "console/teams/_health_cards.html", teams=await src.teams(), src=src)


@router.get("/work/directives/new", response_class=HTMLResponse)
async def new_directive(
    request: Request, team: str = "", ctx: AuthContext = Depends(auth.owner)
) -> HTMLResponse:
    src = source(request, ctx)
    return render(
        request,
        "console/teams/_new_directive.html",
        assignable=await src.assignable(),
        preset=team if ID.match(team) else "",
        src=src,
    )


@router.post("/work/directives", response_class=HTMLResponse)
async def create_directive(
    request: Request,
    scope: str = Form("people", max_length=8),
    title: str = Form("", max_length=200),
    done: str = Form("", max_length=4000),
    due: str = Form("", max_length=10),
    details: str = Form("", max_length=8000),
    done_when: str = Form("", max_length=1000),
    may_touch: str = Form("", max_length=1000),
    return_format: str = Form("", max_length=1000),
    assignees: list[str] = Form(default=[]),
    past_ok: str = Form("", max_length=3),
    file_ids: list[str] = Form(default=[]),
    ctx: AuthContext = Depends(auth.owner),
) -> Response:
    auth.check_csrf(request)
    src = source(request, ctx)
    if not src.writable:
        return _err("The teams service is not available on this hub yet.", 503)
    fields = directive_fields.compose(done_when, may_touch, return_format)  # EVIDENCE-GATES P3
    details = "\n\n".join(x for x in (details.strip(), fields) if x)
    try:
        d = await src.create_directive(
            past_ok=past_ok == "yes",
            file_ids=[f for f in file_ids if ID.match(f)][:20],
            scope="team" if scope == "team" else "people",
            title=title,
            done=done,
            due=due,
            details=details,
            assignees=[a for a in assignees if ID.match(a)][:20],
        )
    except td.TeamsError as e:
        return _err(str(e))
    return JSONResponse({"ok": True, "id": d["id"]}, headers=SECURITY_HEADERS)


@router.get("/agents/teams/{tid}/members/{aid}", response_class=HTMLResponse)
async def member_drawer(
    tid: str, aid: str, request: Request, ctx: AuthContext = Depends(auth.owner)
) -> HTMLResponse:
    """A team member's card: role, model, context, current work, where they sit in the hierarchy."""
    team = await source(request, ctx).team(_ok(tid))
    m = next((x for x in (team or {}).get("members", []) if x["agent_id"] == aid), None)
    if team is None or m is None:
        raise HTTPException(404, detail={"code": "not_found", "message": "no such team member"})
    boss = next((x for x in team["members"] if x["agent_id"] == m["parent_agent_id"]), None)
    reports = [x for x in team["members"] if x["parent_agent_id"] == aid]
    stopped = getattr(source(request, ctx), "stopped_members", None)
    held = aid in await stopped(_ok(tid)) if stopped else False
    # where it can move: a team of the hub's own on the same machine; a lead only when it is alone
    others = []
    if team.get("mode") != "adopted" and (
        aid != team["lead_agent_id"] or len(team["members"]) == 1
    ):
        others = [
            t
            for t in await source(request, ctx).teams()
            if t["id"] != team["id"]
            and t.get("status") != "archived"
            and t.get("mode") != "adopted"
            and t.get("host") == team.get("host")
        ]
    return render(
        request,
        "console/teams/_member_drawer.html",
        team=team,
        m=m,
        boss=boss,
        reports=reports,
        held=held,
        asleep=team_down.asleep_machine(team),
        others=others,
    )


@router.get("/work/tasks/{task_id}", response_class=HTMLResponse)
@router.get("/agents/teams/{tid}/tasks/{task_id}", response_class=HTMLResponse)
async def task_popup(
    task_id: str, request: Request, tid: str = "", ctx: AuthContext = Depends(auth.owner)
) -> HTMLResponse:
    """The task detail popup (TASK-195): a server-rendered partial loaded into a centered <dialog>."""
    return await _task_panel(request, ctx, _ok(task_id), tid)


@router.post("/work/tasks/{task_id}/reassign")
async def task_reassign(
    task_id: str,
    request: Request,
    assignee: str = Form(default="", max_length=64),
    ctx: AuthContext = Depends(auth.owner),
) -> Response:
    auth.check_csrf(request)
    outsider = await get_db(request).fetchone(
        "SELECT 1 FROM tasks t WHERE t.message_id=? AND t.team_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM team_members m"
        " WHERE m.team_id=t.team_id AND m.agent_id=? AND m.removed_at IS NULL)",
        (_ok(task_id), assignee),
    )
    if outsider and assignee and _setters() is not None:
        return await _set_on_task(request, ctx, task_id, "set_task_holder", assignee)
    try:
        await pipeline.reassign(get_db(request), request.app.state, ctx, _ok(task_id), assignee)
    except HubError as e:
        return _err(str(e.detail), e.status_code)
    return JSONResponse({"ok": True}, headers=SECURITY_HEADERS)


@router.post("/work/directive-files", response_class=HTMLResponse)
async def upload_directive_file(
    request: Request, ctx: AuthContext = Depends(auth.owner)
) -> Response:
    """One file per request; csrf and size are checked before the body is read (F6)."""
    auth.check_csrf(request)
    src = source(request, ctx)
    if not src.writable:
        return _err("The teams service is not available on this hub yet.", 503)
    try:
        name, data = await read_upload(request)
        out = await src.upload_directive_file(name, data)
    except HubError as e:
        return _err(
            str(e.detail.get("message", "upload refused"))
            if isinstance(e.detail, dict)
            else str(e.detail),
            e.status_code,
        )
    except td.TeamsError as e:
        return _err(str(e))
    return JSONResponse(
        {"ok": True, "id": out["id"], "name": out["name"]}, headers=SECURITY_HEADERS
    )


@router.get("/work/directives/{did}/files/{file_id}")
async def directive_file(
    did: str, file_id: str, request: Request, ctx: AuthContext = Depends(auth.owner)
) -> Response:
    try:
        meta, path = await source(request, ctx).directive_file(_ok(did), _ok(file_id))
    except td.TeamsError:
        raise HTTPException(404, detail={"code": "not_found", "message": "no such file"}) from None
    return FileResponse(
        path, media_type=meta["mime"], filename=meta["name"], content_disposition_type="attachment",
        headers={**SECURITY_HEADERS, "X-Content-Type-Options": "nosniff"},
    )  # fmt: skip


@router.post("/work/directives/{did}/{action}", response_class=HTMLResponse)
async def directive_action(
    did: str, action: str, request: Request, ctx: AuthContext = Depends(auth.owner)
) -> Response:
    auth.check_csrf(request)
    src = source(request, ctx)
    if not src.writable:
        return _err("The teams service is not available on this hub yet.", 503)
    form = {k: v[:8000] for k, v in (await request.form()).items() if isinstance(v, str)}
    try:
        await src.directive_action(_ok(did), action, form)
    except td.TeamsError as e:
        return _err(str(e))
    return JSONResponse({"ok": True, "id": did}, headers=SECURITY_HEADERS)


@router.get("/work/directives/{did}", response_class=HTMLResponse)
async def directive_drawer(
    did: str, request: Request, ctx: AuthContext = Depends(auth.owner)
) -> HTMLResponse:
    d = await source(request, ctx).directive(_ok(did))
    if d is None:
        raise HTTPException(404, detail={"code": "not_found", "message": "no such directive"})
    return render(request, "console/teams/_directive_drawer.html", d=d, td=td)


# ---------------------------------------------------------------- Work tab: team page (control panel)
@router.get("/work/teams/{tid}", response_class=HTMLResponse)
async def team_page(tid: str, request: Request) -> Response:
    got = await _owner_or_redirect(request)
    if isinstance(got, Response):
        return got
    ctx = got
    src = source(request, ctx)
    team = await src.team(_ok(tid))
    if team is None:
        raise HTTPException(404, detail={"code": "not_found", "message": "no such team"})
    return render(
        request,
        "console/teams/team_page.html",
        team=team,
        td=td,
        truth_on=truth.ON,
        **await chrome(request, got, "work"),
    )


# ---------------------------------------------------------------- PIPELINE-TRUTH: board vs git
async def _truth_view(request: Request, tid: str) -> Response:
    db = get_db(request)
    snap = await truth.snapshot(db)
    home = await db.fetchone("SELECT home_dir FROM teams WHERE id=?", (tid,))
    if snap is None or home is None:
        return HTMLResponse("")
    titles = {
        r["id"]: (r["body"] or "").split("\n")[0][:120]
        for r in await db.fetchall(
            "SELECT t.message_id AS id, m.body FROM tasks t JOIN messages m ON m.id=t.message_id WHERE t.team_id=?",
            (tid,),
        )
    }
    repo = Path(home["home_dir"] or "").name
    mine = {
        "at": snap["at"],
        "stale": [
            {**c, "title": titles.get(c["id"], c["id"])} for c in snap["stale"] if c["team"] == tid
        ],
        "loose": [b for b in snap["loose"] if b["team"] == tid],
        "landed": [
            {**c, "title": titles.get(c["id"], c["id"])}
            for c in snap.get("landed", [])
            if c["team"] == tid
        ],
        "deliverables": [
            {**d, "title": titles.get(d["id"], d["id"])}
            for d in snap.get("deliverables", [])
            if d["team"] == tid
        ],
        "unlinked": [u for u in snap["unlinked"] if u["repo"] == repo],
        "hooks_missing": repo in (snap.get("coverage") or {}).get("missing", []),
    }
    mine["unlinked_n"] = snap.get("unlinked_by_repo", {}).get(repo, len(mine["unlinked"]))
    if not (
        mine["stale"]
        or mine["loose"]
        or mine["unlinked_n"]
        or mine["deliverables"]
        or mine["landed"]
        or mine["hooks_missing"]
    ):
        return HTMLResponse("")  # everything is linked: no panel at all
    return render(request, "console/teams/_truth.html", t=mine, team_id=tid)


@router.get("/fragments/work/teams/{tid}/truth", response_class=HTMLResponse)
async def team_truth(
    tid: str, request: Request, ctx: AuthContext = Depends(auth.owner)
) -> Response:
    return await _truth_view(request, _ok(tid))


@router.post("/work/teams/{tid}/truth/history", response_class=HTMLResponse)
async def team_truth_history(
    tid: str, request: Request, ctx: AuthContext = Depends(auth.owner)
) -> Response:
    auth.check_csrf(request)
    db, tid = get_db(request), _ok(tid)
    home = await db.fetchone("SELECT home_dir FROM teams WHERE id=?", (tid,))
    if not truth.ON or home is None or not home["home_dir"]:
        raise HTTPException(404, detail={"code": "not_found", "message": "no such team"})
    await truth.mark_history(db, ctx.agent_id, Path(home["home_dir"]).name)
    return await _truth_view(request, tid)


@router.post("/work/teams/{tid}/truth/{task_id}/{action}", response_class=HTMLResponse)
async def team_truth_settle(
    tid: str, task_id: str, action: str, request: Request, ctx: AuthContext = Depends(auth.owner)
) -> Response:
    auth.check_csrf(request)
    if not truth.ON or action not in ("close", "park", "accept"):
        raise HTTPException(404, detail={"code": "not_found", "message": "no such action"})
    db, tid = get_db(request), _ok(tid)
    if (
        await db.fetchone("SELECT 1 FROM tasks WHERE message_id=? AND team_id=?", (task_id, tid))
        is None
    ):
        raise HTTPException(404, detail={"code": "not_found", "message": "no such task"})
    await truth.settle(db, request.app.state, ctx.agent_id, task_id, action)
    return await _truth_view(request, tid)


# ---------------------------------------------------------------- Messages panel (TASK-165)
async def _messages_view(
    request: Request, ctx: AuthContext, tid: str, want: str, result: dict | None
) -> Response:
    src = source(request, ctx)
    team = await src.team(tid)
    if team is None:
        return _err("No such team.", 404)
    db = get_db(request)
    view = await team_messages.thread(db, team, want, ctx.agent_id)
    return render(request, "console/teams/_messages.html", team=team, v=view, result=result)


@router.get("/fragments/work/teams/{tid}/messages", response_class=HTMLResponse)
async def team_messages_fragment(
    tid: str, request: Request, who: str = "", ctx: AuthContext = Depends(auth.owner)
) -> Response:
    return await _messages_view(request, ctx, _ok(tid), who[:80], None)


@router.post("/work/teams/{tid}/messages", response_class=HTMLResponse)
async def team_messages_send(
    tid: str,
    request: Request,
    who: str = Form("", max_length=80),
    body: str = Form("", max_length=16000),
    mentions: str = Form(
        "", max_length=300
    ),  # @ids parsed from the text by the composer (team room only)
    attachments: list[str] = Form(default=[], max_length=5),  # upload ids (TASK-165)
    ctx: AuthContext = Depends(auth.owner),
) -> Response:
    """Send as ayman to the lead / a member (a DM) or to the team room, through the normal message service."""
    auth.check_csrf(request)
    tid = _ok(tid)
    team = await source(request, ctx).team(tid)
    if team is None:
        return _err("No such team.", 404)
    kind, ident = team_messages.pick(team, who)
    ids = [a for a in attachments if ID.match(a)][:5]
    if not body.strip() and not ids:
        return await _messages_view(
            request, ctx, tid, who, {"ok": False, "text": "Write something first."}
        )
    db = get_db(request)
    try:
        if kind == "dm":
            sent = await messages.send_dm(
                db, ctx, ident, body, limits=get_limits(request.app.state), attachments=ids or None
            )
        else:
            wanted = [
                m for m in (x.strip().lstrip("@") for x in mentions.split(",")) if ID.match(m)
            ][:10]
            sent = await messages.send_message(
                db,
                ctx,
                ident,
                body,
                mentions=wanted or None,
                limits=get_limits(request.app.state),
                attachments=ids or None,
            )
        await messages.notify_committed(request.app.state, db, sent, ctx.agent_id)
        async with db.write() as c:
            await audit(
                c,
                ctx.agent_id,
                "console.team_message",
                ident,
                {"message": sent["id"], "team": tid, "ip": client_ip(request)},
            )
        result = {"ok": True, "text": ""}
    except HubError as e:
        detail = (
            e.detail if isinstance(e.detail, str) else (e.detail or {}).get("message", "refused")
        )
        result = {"ok": False, "text": f"not sent: {detail} ({e.status_code})"}
    return await _messages_view(request, ctx, tid, who, result)


@router.get("/fragments/work/teams/{tid}/{part}", response_class=HTMLResponse)
async def team_part(
    tid: str, part: str, request: Request, who: str = "", ctx: AuthContext = Depends(auth.owner)
) -> HTMLResponse:
    src = source(request, ctx)
    team = await src.team(_ok(tid))
    if team is None:
        raise HTTPException(404, detail={"code": "not_found", "message": "no such team"})
    if part == "stats":
        return render(request, "console/teams/_stats.html", team=team, st=team["stats"])
    if part == "directives":
        return render(
            request,
            "console/teams/_team_directives.html",
            team=team,
            rows=await src.directives(status="active", team=tid),
        )
    if part == "pipeline":
        tasks = await src.tasks(tid)
        who = who if who in ("", "mine", "open") or ID.match(who) else ""
        return render(
            request,
            "console/teams/_pipeline.html",
            team=team,
            tasks=_filter_tasks(tasks, who),
            who=who,
            td=td,
            all_count=len(tasks),
        )
    if part == "discussion":
        return render(
            request, "console/teams/_discussion.html", team=team, messages=await src.messages(tid)
        )
    if part == "files":
        return render(
            request,
            "console/teams/_files.html",
            team=team,
            f=await src.files(tid),
            td=td,
            can_dl=not src.fixtures,
        )
    if part == "agents":
        return render(request, "console/teams/_agents_grid.html", team=team)
    raise HTTPException(404, detail={"code": "not_found", "message": "no such part"})


def _filter_tasks(tasks: list[dict[str, Any]], who: str) -> list[dict[str, Any]]:
    if who == "open":
        return [t for t in tasks if t["stage"] != "complete"]
    if who == "mine":
        return [
            t
            for t in tasks
            if t["assignee"] == "ayman" or (t["blocker"] and t["blocker"]["on_id"] == "ayman")
        ]
    if who:
        return [t for t in tasks if t["assignee"] == who]
    return tasks


@router.post("/work/teams/{tid}/tasks", response_class=HTMLResponse)
async def add_task(
    tid: str,
    request: Request,
    title: str = Form("", max_length=200),
    assignee: str = Form("", max_length=64),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    auth.check_csrf(request)
    src = source(request, ctx)
    if not src.writable:
        return _err("The teams service is not available on this hub yet.", 503)
    try:
        await src.add_task(_ok(tid), title, assignee if ID.match(assignee) else "")
    except td.TeamsError as e:
        return _err(str(e))
    return HTMLResponse(
        "", headers={**SECURITY_HEADERS, "HX-Trigger": json.dumps({"pipeline-refresh": True})}
    )


@router.post("/work/teams/{tid}/tasks/{task_id}/move", response_class=HTMLResponse)
async def move_task(
    tid: str,
    task_id: str,
    request: Request,
    stage: str = Form("", max_length=20),
    on_kind: str = Form("", max_length=8),
    on_id: str = Form("", max_length=64),
    reason: str = Form("", max_length=300),
    ctx: AuthContext = Depends(auth.owner),
) -> Response:
    """Drag / keyboard / buttons all land here: the same transitions the API allows; a refusal returns 422 + the reason so the UI rolls back."""
    auth.check_csrf(request)
    if stage == "blocked" and not on_kind and on_id:  # the task panel names only who
        on_kind = "owner" if on_id == "ayman" else "agent"
    src = source(request, ctx)
    if not src.writable:
        return _err("The teams service is not available on this hub yet.", 503)
    try:
        t = await src.move_task(
            _ok(task_id), stage, on_kind, on_id if ID.match(on_id) else "", reason, _ok(tid)
        )
    except td.NotFound as e:
        return _err(str(e), 404)
    except td.TeamsError as e:
        return _err(str(e))
    return JSONResponse({"ok": True, "stage": t["stage"]}, headers=SECURITY_HEADERS)


@router.post("/work/teams/{tid}/discussion", response_class=HTMLResponse)
async def post_discussion(
    tid: str,
    request: Request,
    text: str = Form("", max_length=4000),
    attachments: list[str] = Form(default=[], max_length=5),  # upload ids (TASK-165)
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    auth.check_csrf(request)
    src = source(request, ctx)
    if not src.writable:
        return _err("The teams service is not available on this hub yet.", 503)
    try:
        await src.post_message(_ok(tid), text, [a for a in attachments if ID.match(a)][:5])
    except td.TeamsError as e:
        return _err(str(e))
    return render(
        request,
        "console/teams/_discussion.html",
        team=await src.team(tid),
        messages=await src.messages(tid),
    )


# ---------------------------------------------------------------- overview: "Needs you"
@router.get("/fragments/needs-you", response_class=HTMLResponse)
async def needs_you(request: Request, ctx: AuthContext = Depends(auth.owner)) -> HTMLResponse:
    return render(
        request, "console/teams/_needs_you.html", items=await source(request, ctx).needs_you()
    )


# ---------------------------------------------------------------- team files (upload and download)
MAX_UPLOAD = 10 * 1024 * 1024


@router.post("/work/teams/{tid}/files", response_class=HTMLResponse)
async def upload_file(
    tid: str, request: Request, ctx: AuthContext = Depends(auth.owner)
) -> Response:
    """One file per request (multipart field `file`). The size is checked from Content-Length BEFORE the body is parsed, then the
    source applies the type/size/quota rules; a refusal comes back as a readable 4xx."""
    auth.check_csrf(request)
    src = source(request, ctx)
    if not src.writable:
        return _err("The teams service is not available on this hub yet.", 503)
    if (
        await src.team(_ok(tid)) is None
    ):  # an unseen or missing team costs nothing: nothing is spooled
        return _err("no such team", 404)
    raw = request.headers.get("content-length", "")
    if not raw.isdigit():
        return _err("Content-Length is required.", 411)
    if int(raw) > MAX_UPLOAD + 64 * 1024:
        return _err("A file can be at most 10 MB.", 413)
    form = await request.form(max_files=1, max_fields=4)
    up = form.get("file")
    if up is None or isinstance(up, str):
        return _err("Choose a file to upload.")
    data = await up.read(MAX_UPLOAD + 1)
    try:
        row = await src.save_file(_ok(tid), up.filename or "file", data)
    except td.NotFound as e:
        return _err(str(e), 404)
    except td.TeamsError as e:
        return _err(str(e))
    return JSONResponse({"ok": True, "name": row["name"]}, headers=SECURITY_HEADERS)


@router.get("/work/teams/{tid}/files/{fid}")
async def download_file(
    tid: str, fid: str, request: Request, ctx: AuthContext = Depends(auth.owner)
) -> Response:
    got = await source(request, ctx).open_file(_ok(tid), _ok(fid))
    if got is None:
        raise HTTPException(404, detail={"code": "not_found", "message": "no such file"})
    meta, path = got
    return FileResponse(
        path,
        media_type=meta["mime"],
        filename=meta["name"],
        content_disposition_type="attachment",
        headers={"X-Content-Type-Options": "nosniff", **SECURITY_HEADERS},
    )
