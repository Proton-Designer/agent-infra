"""R3 routes: the Rules pages, the top-bar mode pill and the agent drawer's Rules tab. Owner cookie + CSRF, PRIVATE app only.

A change answers 200 with the page body re-rendered and a note (htmx does not swap error statuses), so a refusal such as an
overlapping schedule is shown where it was made. Adding, changing or removing a rule is two-step on the server: without
`confirm=yes` it only says how many agents it reaches.
`danger` in a question: it deletes, removes or switches off, so the keyboard starts on Cancel."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from hub.auth.audit import audit
from hub.auth.deps import AuthContext, get_db
from hub.auth.limiter import client_ip
from hub.console import agents as agents_view
from hub.console import gates_router, service, timefmt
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


def _where(item: str, layer: str = "") -> str:
    """The address of one item of the screen: a reload or Back keeps it."""
    url = f"/dashboard/rules?item={quote(item, safe='')}" if item else "/dashboard/rules"
    return url + (f"&layer={quote(layer, safe='')}" if layer and item else "")


async def _page(
    request: Request, item: str, layer: str = "", note: str = "", bad: bool = False, **extra: Any
) -> dict[str, Any]:
    try:
        data = await view.page(request, get_db(request), item, layer)
    except view.ApiError as e:
        data = {"down": e.message, "item": item}
    return {**data, "note": note, "bad": bad, **extra}


async def _body(
    request: Request,
    item: str,
    layer: str = "",
    note: str = "",
    bad: bool = False,
    **extra: Any,
) -> HTMLResponse:
    """The whole screen again (htmx swaps #rules-root) with the item still selected, and its address kept."""
    ctx = await _page(request, item, layer, note, bad, **extra)
    out = render(request, "console/_rules_home.html", **ctx)
    out.headers["HX-Replace-Url"] = _where(ctx.get("item", item), ctx.get("layer", layer))
    return out


def _refused(message: str) -> HTMLResponse:
    """400 for a write whose layer or target is bad or stale. htmx does not swap a 400: HX-Refresh reloads the page."""
    return HTMLResponse(message, status_code=400, headers={"HX-Refresh": "true"})


def _failed(e: view.ApiError) -> bool:
    return e.status == 400


async def _viewed(request: Request, ctx: AuthContext, what: str) -> None:
    async with get_db(request).write() as c:
        await audit(c, ctx.agent_id, "dashboard.view", what, {"ip": client_ip(request)})


@router.get("/rules", response_class=HTMLResponse)
async def rules_page(
    request: Request,
    item: str = Query(default="", max_length=64),
    layer: str = Query(default="", max_length=160),
) -> Response:
    got = await _owner_or_redirect(request)
    if isinstance(got, Response):
        return got
    await _viewed(request, got, "rules")
    return render(
        request,
        "console/rules.html",
        gd=await gates_router.data(request),
        **await _page(request, item, layer),
        **await _chrome(request, got),
    )


@router.get("/rules/{ruleset_id}", response_class=HTMLResponse)
async def editor_page(
    request: Request,
    ruleset_id: str,
    layer: str = Query(default="", max_length=160),
) -> Response:
    """The old address of one preset (and of one layer of it, which the agent drawer links to): the same item, in the screen."""
    got = await _owner_or_redirect(request)
    if isinstance(got, Response):
        return got
    return RedirectResponse(_where(view.seg(ruleset_id), layer), status_code=303)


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
    item: str = "",
) -> HTMLResponse:
    ask = await view.switch_preview(request, get_db(request), target, ruleset)
    if ruleset is not None:
        ask["until"] = f"Until {until.replace('T', ' ')} {timefmt.zone_words()}." if until else ""
    ask.update(
        fields=[*fields, ("confirm", "yes")],
        action=f"/dashboard/rules-do/{verb}",
        button="Switch",
        cancel=_where(item),
        danger=ruleset is None,  # back to default: what is on now goes off
    )
    return await _body(request, item, ask=ask)


async def _switch(
    request: Request, path: str, body: dict[str, Any], done: str, item: str = ""
) -> HTMLResponse:
    try:
        await view.api(request, "POST", path, json=body)
    except view.ApiError as e:
        return await _body(request, item, "", f"Nothing changed. {e.message}", bad=True)
    page = await _body(request, item, "", done)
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
            return await _ask_switch(request, target, ruleset, "activate", fields, until, ruleset)
    except view.ApiError as e:
        return await _body(request, ruleset, "", f"Nothing changed. {e.message}", bad=True)
    if ends:
        body["until"] = ends
    return await _switch(
        request, "/activate", body, "Switched. Agents get the new rules now.", ruleset
    )


@router.post("/rules-do/deactivate", response_class=HTMLResponse)
async def deactivate(
    request: Request,
    target: str = Form(default="", max_length=80),
    item: str = Form(default="", max_length=64),
    confirm: str = Form(default="", max_length=4),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    auth.check_csrf(request)
    if not view.exact_target(target):
        return _refused(view.STALE)
    if confirm != "yes":
        try:
            fields = [("target", target), ("item", item)]
            return await _ask_switch(request, target, None, "deactivate", fields, "", item)
        except view.ApiError as e:
            return await _body(request, item, "", f"Nothing changed. {e.message}", bad=True)
    return await _switch(request, "/deactivate", {"target": target}, "Back to default.", item)


@router.post("/rules-do/rulesets", response_class=HTMLResponse)
async def new_ruleset(
    request: Request,
    name: str = Form(default="", max_length=60),
    description: str = Form(default="", max_length=300),
    item: str = Form(default="", max_length=64),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    auth.check_csrf(request)
    try:
        made = await view.api(
            request,
            "POST",
            "/rulesets",
            json={"name": name.strip(), "description": description.strip()},
        )
    except view.ApiError as e:
        return await _body(request, item, "", f"Nothing changed. {e.message}", bad=True)
    new = str((made or {}).get("id") or "") if isinstance(made, dict) else ""
    page = await _body(request, new or item, "", "Preset created. Add its rules below.")
    page.headers["HX-Trigger"] = "rules-changed"
    return page


@router.post("/rules-do/{ruleset_id}/duplicate", response_class=HTMLResponse)
async def duplicate(
    request: Request, ruleset_id: str, ctx: AuthContext = Depends(auth.owner)
) -> HTMLResponse:
    """A new preset holding a copy of this one's rules (windows are not copied: two would overlap). Not live until switched on."""
    auth.check_csrf(request)
    try:
        src = await view.api(request, "GET", f"/rulesets/{view.seg(ruleset_id)}")
        made = await view.api(
            request,
            "POST",
            "/rulesets",
            json={"name": f"{src['name']} copy"[:60], "description": src.get("description") or ""},
        )
        new = str(made["id"])
        for r in src.get("rules") or []:
            body: dict[str, Any] = {
                k: r[k] for k in ("rule_key", "value", "locked", "conditions", "note") if k in r
            }
            body["scope_kind"] = r["scope_kind"]
            if r.get("scope_id"):
                body["scope_id"] = r["scope_id"]
            await view.api(request, "POST", f"/rulesets/{view.seg(new)}/rules", json=body)
    except (view.ApiError, KeyError) as e:
        why = e.message if isinstance(e, view.ApiError) else "the copy was not made"
        return await _body(request, ruleset_id, "", f"Nothing copied. {why}", bad=True)
    return await _body(
        request, new, "", f"Copied as {made['name']}. It is off until you switch it on."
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
                danger=True,
                cancel=_where("exceptions"),
            )
            return await _body(request, "exceptions", ask=ask)
        await view.api(request, "DELETE", f"/rules/{view.seg(rule_id)}")
    except view.ApiError as e:
        return await _body(request, "exceptions", "", f"Nothing changed. {e.message}", bad=True)
    return await _body(request, "exceptions", "", "Exception removed.")


# ---------------------------------------------------------------------------------------------- the editor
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
    show: str = Form(default="", max_length=160),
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
                ("layer", layer), ("show", show), ("rule_id", rule_id), ("rule_key", key), ("value", value), ("locked", locked),
                ("repo", repo), ("machine", machine), ("note", note), ("confirm", "yes"),
            ]  # fmt: skip
            ask = {
                "what": f"{'Change' if rule_id else 'Add'} “{view.chip(key, parsed, cat)}”"
                + (" as a locked floor" if locked else ""),
                "reach": reach,
                "fields": fields,
                "action": f"/dashboard/rules-do/{view.seg(ruleset_id)}/rule",
                "button": "Apply",
                "danger": parsed is False,  # the rule is switched off
                "cancel": _where(ruleset_id, show),
            }
            return await _body(request, ruleset_id, show, ask=ask)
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
        return await _body(request, ruleset_id, show, f"Nothing changed. {e.message}", bad=True)
    return await _body(request, ruleset_id, show, "Saved.")


@router.post("/rules-do/{ruleset_id}/rule-remove", response_class=HTMLResponse)
async def remove_rule(
    request: Request,
    ruleset_id: str,
    layer: str = Form(default="", max_length=160),
    show: str = Form(default="", max_length=160),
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
                fields=[("layer", layer), ("show", show), ("rule_id", rule_id), ("confirm", "yes")],
                action=f"/dashboard/rules-do/{view.seg(ruleset_id)}/rule-remove",
                button="Remove",
                danger=True,
                cancel=_where(ruleset_id, show),
            )
            if inline:
                removing = {**ask, "id": rule_id}
                return await _body(request, ruleset_id, show, removing=removing)
            return await _body(request, ruleset_id, show, ask=ask)
        await view.api(request, "DELETE", f"/rules/{view.seg(rule_id)}")
    except view.ApiError as e:
        if _failed(e):
            return _refused(e.message)
        return await _body(request, ruleset_id, show, f"Nothing changed. {e.message}", bad=True)
    return await _body(request, ruleset_id, show, "Rule removed.")


@router.post("/rules-do/{ruleset_id}/schedule", response_class=HTMLResponse)
async def save_schedule(
    request: Request,
    ruleset_id: str,
    layer: str = Form(default="", max_length=160),
    show: str = Form(default="", max_length=160),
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
                ("show", show),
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
                danger=not enabled,  # saved as not enabled, it is switched off
                cancel=_where(ruleset_id, show),
            )
            return await _body(request, ruleset_id, show, ask=ask)
        if schedule_id:
            await view.api(request, "PATCH", f"/schedules/{view.seg(schedule_id)}", json=body)
        else:
            body["ruleset"] = ruleset_id
            await view.api(request, "POST", "/schedules", json=body)
    except view.ApiError as e:
        if _failed(e):
            return _refused(e.message)
        return await _body(request, ruleset_id, show, f"Not saved. {e.message}", bad=True)
    return await _body(request, ruleset_id, show, "Schedule saved.")


@router.post("/rules-do/{ruleset_id}/schedule-remove", response_class=HTMLResponse)
async def remove_schedule(
    request: Request,
    ruleset_id: str,
    layer: str = Form(default="", max_length=160),
    show: str = Form(default="", max_length=160),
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
                fields=[
                    ("layer", layer),
                    ("show", show),
                    ("schedule_id", schedule_id),
                    ("confirm", "yes"),
                ],
                action=f"/dashboard/rules-do/{view.seg(ruleset_id)}/schedule-remove",
                button="Remove window",
                danger=True,
                cancel=_where(ruleset_id, show),
            )
            return await _body(request, ruleset_id, show, ask=ask)
        await view.api(request, "DELETE", f"/schedules/{view.seg(schedule_id)}")
    except view.ApiError as e:
        if _failed(e):
            return _refused(e.message)
        return await _body(request, ruleset_id, show, f"Nothing changed. {e.message}", bad=True)
    return await _body(request, ruleset_id, show, "Schedule removed.")


@router.post("/rules-do/{ruleset_id}/preset", response_class=HTMLResponse)
async def save_preset(
    request: Request,
    ruleset_id: str,
    layer: str = Form(default="", max_length=160),
    show: str = Form(default="", max_length=160),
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
        return await _body(request, ruleset_id, show, f"Not saved. {e.message}", bad=True)
    return await _body(request, ruleset_id, show, "Saved.")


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
                danger=True,
                cancel=_where(ruleset_id),
            )
            return await _body(request, ruleset_id, "", ask=ask)
        await view.api(request, "DELETE", f"/rulesets/{view.seg(ruleset_id)}")
    except view.ApiError as e:
        return await _body(request, ruleset_id, "", f"Not deleted. {e.message}", bad=True)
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
