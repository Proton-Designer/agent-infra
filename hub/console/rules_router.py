"""R3 routes: the Rules pages, the top-bar mode pill and the agent drawer's Rules tab. Owner cookie + CSRF, PRIVATE app only.

A change answers 200 with the page body re-rendered and a note (htmx does not swap error statuses), so a refusal such as an
overlapping schedule is shown where it was made. Adding, changing or removing a rule is two-step on the server: without
`confirm=yes` it only says how many agents it reaches."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response

from hub.auth.audit import audit
from hub.auth.deps import AuthContext, get_db
from hub.auth.limiter import client_ip
from hub.console import agents as agents_view
from hub.console import gates_router, service
from hub.console import rules as view
from hub.console.compress import Compressed
from hub.dashboard import auth
from hub.dashboard.router import _owner_or_redirect, render

router = APIRouter(
    prefix="/dashboard", tags=["console"], include_in_schema=False, route_class=Compressed
)


async def _chrome(request: Request, ctx: AuthContext) -> dict[str, Any]:
    bar = await service.status_bar(get_db(request), request.app.state, ctx.agent_id)
    return {
        "bar": bar,
        "paused": bar["paused"],
        "mode_rows": await view.pill_rows(request, get_db(request)),
        "active": "rules",
    }


async def _landing(request: Request, note: str = "", bad: bool = False) -> dict[str, Any]:
    try:
        data = await view.landing(request, get_db(request))
    except view.ApiError as e:
        data = {"down": e.message}
    return {**data, "note": note, "bad": bad}


async def _editor(
    request: Request, ruleset_id: str, layer: str, note: str = "", bad: bool = False, **extra: Any
) -> dict[str, Any]:
    try:
        data = await view.editor(request, get_db(request), ruleset_id, layer)
    except view.ApiError as e:
        data = {"down": e.message}
    return {**data, "note": note, "bad": bad, **extra}


async def _landing_body(request: Request, note: str = "", bad: bool = False) -> HTMLResponse:
    return render(request, "console/_rules_home.html", **await _landing(request, note, bad))


async def _editor_body(
    request: Request, ruleset_id: str, layer: str, note: str = "", bad: bool = False, **extra: Any
) -> HTMLResponse:
    ctx = await _editor(request, ruleset_id, layer, note, bad, **extra)
    return render(request, "console/_rules_editor.html", **ctx)


def _refused(message: str) -> HTMLResponse:
    """400 for a write whose layer or target is bad or stale. htmx does not swap a 400: HX-Refresh reloads the page."""
    return HTMLResponse(message, status_code=400, headers={"HX-Refresh": "true"})


def _failed(e: view.ApiError) -> bool:
    return e.status == 400


async def _viewed(request: Request, ctx: AuthContext, what: str) -> None:
    async with get_db(request).write() as c:
        await audit(c, ctx.agent_id, "dashboard.view", what, {"ip": client_ip(request)})


@router.get("/rules", response_class=HTMLResponse)
async def rules_page(request: Request) -> Response:
    got = await _owner_or_redirect(request)
    if isinstance(got, Response):
        return got
    await _viewed(request, got, "rules")
    return render(
        request,
        "console/rules.html",
        gd=await gates_router.data(request),
        **await _landing(request),
        **await _chrome(request, got),
    )


@router.get("/rules/{ruleset_id}", response_class=HTMLResponse)
async def editor_page(
    request: Request,
    ruleset_id: str,
    layer: str = Query(default="all", max_length=160),
) -> Response:
    got = await _owner_or_redirect(request)
    if isinstance(got, Response):
        return got
    await _viewed(request, got, "rules.editor")
    ctx = await _editor(request, ruleset_id, layer)
    return render(request, "console/rules_editor.html", **ctx, **await _chrome(request, got))


@router.get("/fragments/rules-pill", response_class=HTMLResponse)
async def pill(request: Request, ctx: AuthContext = Depends(auth.owner)) -> HTMLResponse:
    return render(
        request, "console/_rules_pill.html", rows=await view.pill_rows(request, get_db(request))
    )


# ---------------------------------------------------------------------------------------------- switching
async def _ask_switch(
    request: Request,
    target: str,
    ruleset: str | None,
    verb: str,
    fields: list[tuple[str, str]],
    until: str = "",
) -> HTMLResponse:
    ask = await view.switch_preview(request, get_db(request), target, ruleset)
    if ruleset is not None:
        ask["until"] = f"Until {until.replace('T', ' ')} Central time." if until else ""
    ask.update(
        fields=[*fields, ("confirm", "yes")],
        action=f"/dashboard/rules-do/{verb}",
        button="Switch",
        cancel="/dashboard/rules",
    )
    page = await _landing(request)
    return render(request, "console/_rules_home.html", **page, ask=ask)


async def _switch(request: Request, path: str, body: dict[str, Any], done: str) -> HTMLResponse:
    try:
        await view.api(request, "POST", path, json=body)
    except view.ApiError as e:
        return await _landing_body(request, f"Nothing changed. {e.message}", bad=True)
    page = await _landing_body(request, done)
    page.headers["HX-Trigger"] = "rules-changed"  # the top-bar pill refreshes at once
    return page


@router.post("/rules-do/activate", response_class=HTMLResponse)
async def activate(
    request: Request,
    ruleset: str = Form(default="", max_length=64),
    target: str = Form(default="", max_length=80),
    until: str = Form(default="", max_length=32),
    confirm: str = Form(default="", max_length=4),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    auth.check_csrf(request)
    if not view.exact_target(target):
        return _refused(view.STALE)
    body: dict[str, Any] = {"ruleset": ruleset, "target": target}
    try:
        ends = view.until_of(until)
        if confirm != "yes":
            fields = [("ruleset", ruleset), ("target", target), ("until", until)]
            return await _ask_switch(request, target, ruleset, "activate", fields, until)
    except view.ApiError as e:
        return await _landing_body(request, f"Nothing changed. {e.message}", bad=True)
    if ends:
        body["until"] = ends
    return await _switch(request, "/activate", body, "Switched. Agents get the new rules now.")


@router.post("/rules-do/deactivate", response_class=HTMLResponse)
async def deactivate(
    request: Request,
    target: str = Form(default="", max_length=80),
    confirm: str = Form(default="", max_length=4),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    auth.check_csrf(request)
    if not view.exact_target(target):
        return _refused(view.STALE)
    if confirm != "yes":
        try:
            return await _ask_switch(request, target, None, "deactivate", [("target", target)])
        except view.ApiError as e:
            return await _landing_body(request, f"Nothing changed. {e.message}", bad=True)
    return await _switch(request, "/deactivate", {"target": target}, "Back to default.")


@router.post("/rules-do/rulesets", response_class=HTMLResponse)
async def new_ruleset(
    request: Request,
    name: str = Form(default="", max_length=60),
    description: str = Form(default="", max_length=300),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    auth.check_csrf(request)
    return await _switch(
        request,
        "/rulesets",
        {"name": name.strip(), "description": description.strip()},
        "Preset created. Press Edit to add its rules.",
    )


@router.post("/rules-do/remove-exception", response_class=HTMLResponse)
async def remove_exception(
    request: Request,
    rule_id: str = Form(max_length=64),
    confirm: str = Form(default="", max_length=4),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    auth.check_csrf(request)
    try:
        if confirm != "yes":
            ruleset, rule = await view.find_rule(request, view.seg(rule_id))
            ask = await view.rule_removal(request, get_db(request), ruleset, rule)
            ask.update(
                fields=[("rule_id", rule_id), ("confirm", "yes")],
                action="/dashboard/rules-do/remove-exception",
                button="Remove",
                cancel="/dashboard/rules",
            )
            page = await _landing(request)
            return render(request, "console/_rules_home.html", **page, ask=ask)
        await view.api(request, "DELETE", f"/rules/{view.seg(rule_id)}")
    except view.ApiError as e:
        return await _landing_body(request, f"Nothing changed. {e.message}", bad=True)
    return await _landing_body(request, "Exception removed.")


# ---------------------------------------------------------------------------------------------- the editor
def _layer_url(ruleset_id: str, layer: str) -> str:
    return f"/dashboard/rules/{view.seg(ruleset_id)}?layer={quote(layer, safe='')}"


def _conditions(repo: str, machine: str) -> dict[str, str]:
    return {k: v.strip() for k, v in (("repo", repo), ("machine", machine)) if v.strip()}


@router.get("/rules-do/value-field", response_class=HTMLResponse)
async def value_field(
    request: Request,
    rule_key: str = Query(default="", max_length=80),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    try:
        entry = view.titles(await view.catalog(request)).get(rule_key.strip())
    except view.ApiError:
        entry = None
    return render(request, "console/_rules_value.html", entry=entry, value=None)


@router.post("/rules-do/{ruleset_id}/rule", response_class=HTMLResponse)
async def save_rule(
    request: Request,
    ruleset_id: str,
    layer: str = Form(default="", max_length=160),
    rule_id: str = Form(default="", max_length=64),
    rule_key: str = Form(default="", max_length=80),
    custom_name: str = Form(default="", max_length=60),
    value: str = Form(
        default="", max_length=1000
    ),  # CR LF counts twice here; parse_value holds the 500
    locked: str = Form(default="", max_length=4),
    repo: str = Form(default="", max_length=100),
    machine: str = Form(default="", max_length=100),
    note: str = Form(default="", max_length=500),
    confirm: str = Form(default="", max_length=4),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    """Add (no rule_id) or change (rule_id) one rule of the selected layer."""
    auth.check_csrf(request)
    conditions = _conditions(repo, machine)
    try:
        kind, scope_id, _ = await view.write_layer(
            request, get_db(request), ruleset_id, layer, rule_id
        )
        cat = view.titles(await view.catalog(request))
        key = rule_key.strip()
        if custom_name.strip():
            slug = view.slug(custom_name) or view.fallback_slug(custom_name)
            if not slug:
                raise view.ApiError(422, "Give the custom rule a name with letters or numbers.")
            key = f"custom:{slug}"
        parsed = view.parse_value(key, value, cat)
        if confirm != "yes":
            reach = await view.affects(
                request, get_db(request), kind, scope_id, conditions, bool(locked)
            )
            fields = [
                ("layer", layer), ("rule_id", rule_id), ("rule_key", key), ("value", value), ("locked", locked),
                ("repo", repo), ("machine", machine), ("note", note), ("confirm", "yes"),
            ]  # fmt: skip
            ask = {
                "what": f"{'Change' if rule_id else 'Add'} “{view.chip(key, parsed, cat)}”"
                + (" as a locked floor" if locked else ""),
                "reach": reach,
                "fields": fields,
                "action": f"/dashboard/rules-do/{view.seg(ruleset_id)}/rule",
                "button": "Apply",
                "cancel": _layer_url(ruleset_id, layer),
            }
            return await _editor_body(request, ruleset_id, layer, ask=ask)
        body: dict[str, Any] = {
            "value": parsed,
            "locked": bool(locked),
            "conditions": conditions,
            "note": note.strip(),
        }
        if rule_id:
            await view.api(request, "PATCH", f"/rules/{view.seg(rule_id)}", json=body)
        else:
            body.update(scope_kind=kind, rule_key=key)
            if scope_id:
                body["scope_id"] = scope_id
            await view.api(request, "POST", f"/rulesets/{view.seg(ruleset_id)}/rules", json=body)
    except view.ApiError as e:
        if _failed(e):
            return _refused(e.message)
        return await _editor_body(
            request, ruleset_id, layer, f"Nothing changed. {e.message}", bad=True
        )
    return await _editor_body(request, ruleset_id, layer, "Saved.")


@router.post("/rules-do/{ruleset_id}/rule-remove", response_class=HTMLResponse)
async def remove_rule(
    request: Request,
    ruleset_id: str,
    layer: str = Form(default="", max_length=160),
    rule_id: str = Form(max_length=64),
    confirm: str = Form(default="", max_length=4),
    inline: str = Form(default="", max_length=4),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    """Without confirm=yes nothing is removed: the answer says whom it reaches, in the rule's own row when `inline`."""
    auth.check_csrf(request)
    try:
        view.seg(rule_id)
        kind, scope_id, rule = await view.write_layer(
            request, get_db(request), ruleset_id, layer, rule_id
        )
        assert rule is not None
        if confirm != "yes":
            ruleset, _ = await view.find_rule(request, rule_id)
            ask = await view.rule_removal(request, get_db(request), ruleset, rule)
            ask.update(
                fields=[("layer", layer), ("rule_id", rule_id), ("confirm", "yes")],
                action=f"/dashboard/rules-do/{view.seg(ruleset_id)}/rule-remove",
                button="Remove",
                cancel=_layer_url(ruleset_id, layer),
            )
            if inline:
                removing = {**ask, "id": rule_id}
                return await _editor_body(request, ruleset_id, layer, removing=removing)
            return await _editor_body(request, ruleset_id, layer, ask=ask)
        await view.api(request, "DELETE", f"/rules/{view.seg(rule_id)}")
    except view.ApiError as e:
        if _failed(e):
            return _refused(e.message)
        return await _editor_body(
            request, ruleset_id, layer, f"Nothing changed. {e.message}", bad=True
        )
    return await _editor_body(request, ruleset_id, layer, "Rule removed.")


@router.post("/rules-do/{ruleset_id}/schedule", response_class=HTMLResponse)
async def save_schedule(
    request: Request,
    ruleset_id: str,
    layer: str = Form(default="", max_length=160),
    schedule_id: str = Form(default="", max_length=64),
    days: list[str] = Form(default=[]),
    start: str = Form(default="", max_length=5),
    end: str = Form(default="", max_length=5),
    target: str = Form(default="", max_length=80),
    enabled: str = Form(default="", max_length=4),
    confirm: str = Form(default="", max_length=4),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    auth.check_csrf(request)
    body: dict[str, Any] = {
        "target": target,
        "days": [d for d in view.DAYS if d in days],
        "start": start,
        "end": end,
        "enabled": bool(enabled),
    }
    try:
        await view.write_layer(request, get_db(request), ruleset_id, layer)
        if not view.exact_target(target):
            raise view.ApiError(400, view.STALE)
        if not body["days"]:
            raise view.ApiError(422, "Pick at least one day.")
        if not start or not end:
            raise view.ApiError(422, "Give a start and an end time.")
        if confirm != "yes":
            ask = await view.schedule_preview(request, get_db(request), ruleset_id, body)
            fields = [
                ("layer", layer),
                ("schedule_id", schedule_id),
                ("start", start),
                ("end", end),
            ]
            fields += [("target", target), ("enabled", enabled), ("confirm", "yes")]
            fields += [("days", d) for d in body["days"]]
            ask.update(
                fields=fields,
                action=f"/dashboard/rules-do/{view.seg(ruleset_id)}/schedule",
                button="Save window",
                cancel=_layer_url(ruleset_id, layer),
            )
            return await _editor_body(request, ruleset_id, layer, ask=ask)
        if schedule_id:
            await view.api(request, "PATCH", f"/schedules/{view.seg(schedule_id)}", json=body)
        else:
            body["ruleset"] = ruleset_id
            await view.api(request, "POST", "/schedules", json=body)
    except view.ApiError as e:
        if _failed(e):
            return _refused(e.message)
        return await _editor_body(request, ruleset_id, layer, f"Not saved. {e.message}", bad=True)
    return await _editor_body(request, ruleset_id, layer, "Schedule saved.")


@router.post("/rules-do/{ruleset_id}/schedule-remove", response_class=HTMLResponse)
async def remove_schedule(
    request: Request,
    ruleset_id: str,
    layer: str = Form(default="", max_length=160),
    schedule_id: str = Form(max_length=64),
    confirm: str = Form(default="", max_length=4),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    auth.check_csrf(request)
    try:
        await view.write_layer(request, get_db(request), ruleset_id, layer)
        view.seg(schedule_id)
        ask = await view.schedule_removal(request, get_db(request), ruleset_id, schedule_id)
        if confirm != "yes":
            ask.update(
                fields=[("layer", layer), ("schedule_id", schedule_id), ("confirm", "yes")],
                action=f"/dashboard/rules-do/{view.seg(ruleset_id)}/schedule-remove",
                button="Remove window",
                cancel=_layer_url(ruleset_id, layer),
            )
            return await _editor_body(request, ruleset_id, layer, ask=ask)
        await view.api(request, "DELETE", f"/schedules/{view.seg(schedule_id)}")
    except view.ApiError as e:
        if _failed(e):
            return _refused(e.message)
        return await _editor_body(
            request, ruleset_id, layer, f"Nothing changed. {e.message}", bad=True
        )
    return await _editor_body(request, ruleset_id, layer, "Schedule removed.")


@router.post("/rules-do/{ruleset_id}/preset", response_class=HTMLResponse)
async def save_preset(
    request: Request,
    ruleset_id: str,
    layer: str = Form(default="", max_length=160),
    name: str = Form(default="", max_length=60),
    description: str = Form(default="", max_length=300),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    auth.check_csrf(request)
    try:
        await view.write_layer(request, get_db(request), ruleset_id, layer)
        await view.api(
            request,
            "PATCH",
            f"/rulesets/{view.seg(ruleset_id)}",
            json={"name": name.strip(), "description": description.strip()},
        )
    except view.ApiError as e:
        if _failed(e):
            return _refused(e.message)
        return await _editor_body(request, ruleset_id, layer, f"Not saved. {e.message}", bad=True)
    return await _editor_body(request, ruleset_id, layer, "Saved.")


@router.post("/rules-do/{ruleset_id}/preset-delete", response_class=HTMLResponse)
async def delete_preset(
    request: Request,
    ruleset_id: str,
    confirm: str = Form(default="", max_length=4),
    ctx: AuthContext = Depends(auth.owner),
) -> Response:
    auth.check_csrf(request)
    try:
        if confirm != "yes":
            ask = await view.preset_removal(request, get_db(request), ruleset_id)
            ask.update(
                fields=[("confirm", "yes")],
                action=f"/dashboard/rules-do/{view.seg(ruleset_id)}/preset-delete",
                button="Delete preset",
                cancel=_layer_url(ruleset_id, "all"),
            )
            return await _editor_body(request, ruleset_id, "all", ask=ask)
        await view.api(request, "DELETE", f"/rulesets/{view.seg(ruleset_id)}")
    except view.ApiError as e:
        return await _editor_body(request, ruleset_id, "all", f"Not deleted. {e.message}", bad=True)
    return HTMLResponse("", headers={"HX-Redirect": "/dashboard/rules"})


# ---------------------------------------------------------------------------------------------- effective rules
@router.get("/rules-do/effective", response_class=HTMLResponse)
async def effective_preview(
    request: Request,
    agent: str = Query(default="", max_length=64),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    e, why = None, ""
    if agent:
        if not view.ID_RE.match(agent):
            raise HTTPException(404, "no such agent")
        try:
            e = await view.effective(request, get_db(request), agent)
        except view.ApiError as err:
            why = err.message
    return render(request, "console/_rules_effective.html", e=e, why=why)


@router.get("/agents/{agent_id}/rules", response_class=HTMLResponse)
async def drawer_rules(
    request: Request, agent_id: str, ctx: AuthContext = Depends(auth.owner)
) -> HTMLResponse:
    if not view.ID_RE.match(agent_id):
        raise HTTPException(404, "no such agent")
    row = await get_db(request).fetchone(
        "SELECT id FROM agents WHERE id=? AND revoked_at IS NULL", (agent_id,)
    )
    if row is None:
        raise HTTPException(404, "no such agent")
    e, why = None, ""
    try:
        e = await view.effective(request, get_db(request), agent_id)
    except view.ApiError as err:
        why = err.message
    head = await agents_view.header(get_db(request), agent_id)
    return render(request, "console/_rules_drawer.html", e=e, why=why, agent_id=agent_id, h=head)
