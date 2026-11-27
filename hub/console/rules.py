"""R3: the data behind the Rules screens.

Everything is read and changed through the owner API under /v1/rules (the contract), called in-process with the owner's own
cookie, so validation and audit happen once, in the backend. `app.state.rules_api` replaces the caller (tests use a fake).
Names, notes and violation details are untrusted text: Jinja autoescapes them and none of them is ever marked safe."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx
from fastapi import Request

from hub.agents.label import owner_label
from hub.console import timefmt
from hub.dashboard import auth
from hub.db.conn import Database
from hub.rules.service import platform_of

TZ = "America/Chicago"
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
DAY_NAMES: dict[str, str] = dict(
    zip(DAYS, ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"), strict=True)
)
PLATFORMS = {"claude_code": "Claude Code", "claude_ai": "Claude.ai (cloud)", "gemini": "Gemini",
             "codex": "Codex", "other": "Other"}  # fmt: skip
SCOPE_NAMES = {
    "all": "Everyone",
    "platform": "Platform",
    "team": "Team",
    "role": "Role",
    "agent": "Agent",
}
ENFORCEMENT = {
    "tools": ("Tools", "The agent's tools refuse it"),
    "hub": ("Hub", "The hub enforces it"),
    "reminder": ("Reminder", "The agent is told; nothing blocks it"),
    "na": ("n/a", "Does not apply on this platform"),
}
OWNER_NOTE = (
    "A change made by hand wins until its end time, or until the next scheduled start or end for that target, "
    "whichever comes first."
)
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,63}$")


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


class HubApi:
    """The owner API of this same app, called in-process as the signed-in owner. Never call it inside `db.write()`."""

    async def call(
        self,
        request: Request,
        method: str,
        path: str,
        *,
        json: Mapping[str, Any] | None = None,
        params: Mapping[str, Any] | None = None,
    ) -> Any:
        client = request.client
        transport = httpx.ASGITransport(
            app=request.app,
            client=(client.host, client.port) if client else ("127.0.0.1", 0),
            raise_app_exceptions=False,
        )
        base = f"{request.url.scheme}://{request.headers.get('host') or '127.0.0.1'}"
        cookie = request.cookies.get(auth.COOKIE, "")
        async with httpx.AsyncClient(transport=transport, base_url=base) as c:
            r = await c.request(
                method,
                "/v1/rules" + path,
                json=json,
                params=params,
                headers={"hx-request": "true", "cookie": f"{auth.COOKIE}={cookie}"},
            )
        return read(r.status_code, r)


def read(status: int, r: httpx.Response) -> Any:
    try:
        body = r.json()
    except ValueError:
        body = None
    if status < 300:
        if not isinstance(body, dict):
            raise ApiError(502, "The rules service sent an answer the console cannot read.")
        return body
    detail = body.get("detail") if isinstance(body, dict) else None
    if isinstance(detail, dict):
        detail = detail.get("message") or detail.get("code")
    if status == 404 and detail in (None, "Not Found"):
        raise ApiError(404, "The rules service is not available on this hub.")
    if isinstance(detail, list):  # FastAPI's own validation errors
        detail = "; ".join(str(d.get("msg", "invalid")) for d in detail if isinstance(d, dict))
    raise ApiError(status, str(detail or f"The rules service answered {status}.")[:300])


async def api(
    request: Request,
    method: str,
    path: str,
    *,
    json: Mapping[str, Any] | None = None,
    params: Mapping[str, Any] | None = None,
) -> Any:
    impl = getattr(request.app.state, "rules_api", None) or HubApi()
    return await impl.call(request, method, path, json=json, params=params)


def seg(value: str) -> str:
    """One path segment of an id we received from the browser."""
    if not ID_RE.match(value) or ".." in value:
        raise ApiError(404, "No such item.")
    return quote(value, safe="")


# ---------------------------------------------------------------------------------------------- who rules can apply to
async def directory(db: Database) -> dict[str, Any]:
    """Teams, roles and agents, with display names, for the layer tree and the pickers."""
    teams = {
        r["id"]: r["name"]
        for r in await db.fetchall(
            "SELECT id, name FROM teams WHERE status<>'archived' ORDER BY name"
        )
    }
    agents = {}
    for r in await db.fetchall(
        "SELECT id, display_name, kind, wake FROM agents WHERE revoked_at IS NULL "
        "AND kind NOT IN ('human','system') ORDER BY id"
    ):
        agents[r["id"]] = {
            "name": owner_label(r["id"], r["display_name"]),
            "platform": platform_of(r["id"], r["kind"], r["wake"]),
        }
    roles = [
        r["role"]
        for r in await db.fetchall(
            "SELECT role_key AS role FROM team_members WHERE removed_at IS NULL "
            "UNION SELECT name FROM roles ORDER BY 1"
        )
    ]
    return {"teams": teams, "agents": agents, "roles": roles}


def scope_label(kind: str, scope_id: str | None, who: Mapping[str, Any]) -> str:
    if kind == "all":
        return "Everyone"
    key = scope_id or ""
    if kind == "platform":
        return PLATFORMS.get(key, key)
    if kind == "team":
        return who["teams"].get(key, key)
    if kind == "agent":
        return who["agents"].get(key, {}).get("name", key)
    return f"Role: {key}"


def target_label(target: str, who: Mapping[str, Any]) -> str:
    if target == "all":
        return "everyone"
    team = target.removeprefix("team:")
    return who["teams"].get(team, team)


def targets(who: Mapping[str, Any]) -> list[tuple[str, str]]:
    return [("all", "Everyone"), *((f"team:{i}", n) for i, n in who["teams"].items())]


def parse_layer(layer: str) -> tuple[str, str | None]:
    kind, _, scope_id = (layer or "all").partition(":")
    if kind == "all" or kind not in SCOPE_NAMES or not scope_id or not ID_RE.match(scope_id):
        return "all", None
    return kind, scope_id


# ---------------------------------------------------------------------------------------------- words
def titles(catalog: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {c["key"]: c for c in catalog}


def rule_title(key: str, cat: Mapping[str, Any]) -> str:
    entry = cat.get(key)
    return entry["title"] if entry else key.removeprefix("custom:").replace("-", " ")


def value_text(value: Any) -> str:
    if value is True:
        return "on"
    if value is False:
        return "off"
    return str(value).replace("_", " ")


def chip(key: str, value: Any, cat: Mapping[str, Any]) -> str:
    title = rule_title(key, cat)
    if value is True:
        return title
    if value is False:
        return f"{title}: off"
    if key.startswith("custom:"):
        return title
    suffix = "%" if key.endswith("_pct") else ""
    return f"{title}: {value_text(value)}{suffix}"


def clock(hhmm: str) -> str:
    try:
        h, m = (int(x) for x in hhmm.split(":"))
    except ValueError:
        return hhmm
    return f"{h % 12 or 12}:{m:02d} {'AM' if h < 12 else 'PM'}"


def days_text(days: list[str]) -> str:
    ordered = [d for d in DAYS if d in days]
    if len(ordered) == 7:
        return "Every day"
    if ordered == list(DAYS[:5]):
        return "Mon–Fri"
    if ordered == list(DAYS[5:]):
        return "Weekends"
    return ", ".join(DAY_NAMES[d] for d in ordered) or "No days"


def schedule_line(s: Mapping[str, Any], who: Mapping[str, Any]) -> str:
    start, end = str(s.get("start", "")), str(s.get("end", ""))
    when = days_text(list(s.get("days") or []))
    if when == "Every day" and end <= start:
        when = "Every night"
    tz = "" if s.get("tz", TZ) == TZ else f" ({s.get('tz')})"
    off = "" if s.get("enabled") else " · off"
    return f"{when} {clock(start)} – {clock(end)}{tz} · {target_label(s.get('target', 'all'), who)}{off}"


def when_text(ts: str | None) -> str:
    return timefmt.w12(ts) if ts else ""


def until_of(raw: str, now: datetime | None = None) -> str | None:
    """The 'until' box: a local (America/Chicago) date-time, or empty. Returns UTC ISO."""
    if not raw.strip():
        return None
    try:
        local = datetime.fromisoformat(raw.strip())
    except ValueError as e:
        raise ApiError(422, "Enter the end as a date and time.") from e
    at = local.replace(tzinfo=local.tzinfo or ZoneInfo(TZ)).astimezone(UTC)
    now = now or datetime.now(UTC)
    if at <= now:
        raise ApiError(422, "The end time is in the past.")
    if at > now + timedelta(days=366):
        raise ApiError(422, "The end time is more than a year away.")
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


def slug(name: str) -> str:
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", ascii_name.lower()).strip("-")[:40].strip("-")


def parse_value(key: str, raw: str, cat: Mapping[str, Any]) -> Any:
    """The form's string as the catalog's type. The backend validates again."""
    raw = raw.strip()
    if key.startswith("custom:"):
        if not raw:
            raise ApiError(422, "Write what the rule says.")
        return raw
    entry = cat.get(key)
    if entry is None:
        raise ApiError(422, "Pick a rule from the list.")
    kind = entry["value_type"]
    if kind == "bool":
        if raw not in ("on", "off"):
            raise ApiError(422, "Choose on or off.")
        return raw == "on"
    if kind == "int":
        try:
            return int(raw)
        except ValueError as e:
            raise ApiError(422, "Enter a whole number.") from e
    if kind == "enum" and raw not in (entry.get("choices") or []):
        raise ApiError(422, "Pick one of the choices.")
    return raw


# ---------------------------------------------------------------------------------------------- page data
def describe_rules(
    rules: list[dict[str, Any]], cat: Mapping[str, Any], who: Mapping[str, Any]
) -> list[dict[str, Any]]:
    return [
        {
            **r,
            "title": rule_title(r["rule_key"], cat),
            "shown": value_text(r["value"]),
            "chip": chip(r["rule_key"], r["value"], cat),
            "scope": scope_label(r["scope_kind"], r.get("scope_id"), who),
            "entry": cat.get(r["rule_key"]),
            "where": " · ".join(f"{k}: {v}" for k, v in (r.get("conditions") or {}).items() if v),
        }
        for r in rules
    ]


def preset_card(
    ruleset: Mapping[str, Any], cat: Mapping[str, Any], who: Mapping[str, Any]
) -> dict[str, Any]:
    rules = describe_rules(list(ruleset.get("rules") or []), cat, who)
    live = [target_label(t, who) for t in ruleset.get("active_targets") or []]
    return {
        "id": ruleset["id"],
        "name": ruleset["name"],
        "description": ruleset.get("description") or "",
        "is_default": bool(ruleset.get("is_default")),
        "rules": [
            r["chip"] + ("" if r["scope_kind"] == "all" else f" ({r['scope']})") for r in rules
        ],
        "schedules": [schedule_line(s, who) for s in ruleset.get("schedules") or []],
        "live": live,
    }


def active_rows(activations: list[dict[str, Any]], who: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            **a,
            "target_name": target_label(a["target"], who),
            "started": when_text(a.get("started_at")),
            "ends": when_text(a.get("until")),
            "how": "on schedule" if a.get("source") == "schedule" else "switched by hand",
        }
        for a in activations
    ]


async def catalog(request: Request) -> list[dict[str, Any]]:
    return list((await api(request, "GET", "/catalog")).get("catalog") or [])


async def landing(request: Request, db: Database) -> dict[str, Any]:
    who = await directory(db)
    cat = titles(await catalog(request))
    rulesets = list((await api(request, "GET", "/rulesets")).get("rulesets") or [])
    activations = list((await api(request, "GET", "/activations")).get("activations") or [])
    seen = list(
        (await api(request, "GET", "/violations", params={"limit": 15})).get("violations") or []
    )
    floors, exceptions = [], []
    for rs in rulesets:
        for r in describe_rules(list(rs.get("rules") or []), cat, who):
            r = {**r, "ruleset_name": rs["name"], "is_default": bool(rs.get("is_default"))}
            if r.get("locked"):
                floors.append(r)
            elif r["scope_kind"] in ("agent", "role"):
                exceptions.append(r)
    return {
        "presets": [preset_card(rs, cat, who) for rs in rulesets],
        "modes": [(rs["id"], rs["name"]) for rs in rulesets if not rs.get("is_default")],
        "default_name": next((rs["name"] for rs in rulesets if rs.get("is_default")), "Default"),
        "live_now": active_rows(activations, who),
        "targets": targets(who),
        "floors": floors,
        "exceptions": exceptions,
        "violations": [
            {
                "who": who["agents"].get(v["agent_id"], {}).get("name", v["agent_id"]),
                "title": rule_title(v["rule_key"], cat),
                "detail": v.get("detail") or "",
                "at": v.get("at"),
                "when": when_text(v.get("at")),
                "source": v.get("source") or "",
            }
            for v in seen
        ],
        "owner_note": OWNER_NOTE,
    }


def tree(
    rules: list[dict[str, Any]], who: Mapping[str, Any], selected: str
) -> list[dict[str, Any]]:
    counts: dict[str, int] = {}
    for r in rules:
        key = "all" if r["scope_kind"] == "all" else f"{r['scope_kind']}:{r.get('scope_id')}"
        counts[key] = counts.get(key, 0) + 1

    def node(layer: str, label: str) -> dict[str, Any]:
        return {
            "layer": layer,
            "label": label,
            "count": counts.get(layer, 0),
            "on": layer == selected,
        }

    return [
        {"title": "", "nodes": [node("all", "Everyone")]},
        {"title": "Platforms", "nodes": [node(f"platform:{k}", v) for k, v in PLATFORMS.items()]},
        {"title": "Teams", "nodes": [node(f"team:{k}", v) for k, v in who["teams"].items()]},
        {"title": "Roles", "nodes": [node(f"role:{r}", r) for r in who["roles"]]},
        {
            "title": "Agents",
            "nodes": [node(f"agent:{k}", v["name"]) for k, v in who["agents"].items()],
        },
    ]


def effective_rows(
    rules: list[dict[str, Any]], names: Mapping[str, str], who: Mapping[str, Any]
) -> list[dict[str, Any]]:
    out = []
    for r in rules:
        src = r.get("source") or {}
        label, tip = ENFORCEMENT.get(r.get("enforcement", ""), (r.get("enforcement", ""), ""))
        ruleset = str(src.get("ruleset", ""))
        out.append(
            {
                "key": r["key"],
                "title": r.get("title") or r["key"],
                "shown": value_text(r.get("value")),
                "locked": bool(r.get("locked")),
                "from": scope_label(src.get("scope_kind", "all"), src.get("scope_id"), who),
                "ruleset": names.get(ruleset, ruleset),
                "enforcement": r.get("enforcement", ""),
                "enforced": label,
                "tip": tip,
                "beats": len(r.get("overridden") or []),
            }
        )
    return out


async def effective(request: Request, db: Database, agent_id: str) -> dict[str, Any]:
    who = await directory(db)
    got = await api(request, "GET", "/preview", params={"agent": agent_id})
    rulesets = list((await api(request, "GET", "/rulesets")).get("rulesets") or [])
    names = {rs["id"]: rs["name"] for rs in rulesets}
    current, loaded = got.get("hash") or "", got.get("loaded_hash") or ""
    return {
        "agent": agent_id,
        "name": who["agents"].get(agent_id, {}).get("name", agent_id),
        "platform": PLATFORMS.get(got.get("platform", ""), got.get("platform", "")),
        "rows": effective_rows(list(got.get("rules") or []), names, who),
        "text": got.get("text") or "",
        "hash": current[:8],
        "loaded": loaded[:8],
        "loaded_when": when_text(got.get("loaded_at")),
        "drift": bool(loaded) and loaded != current,
        "modes": [m.get("name", "") for m in got.get("active_modes") or []],
        "default_id": next((rs["id"] for rs in rulesets if rs.get("is_default")), ""),
    }


async def editor(request: Request, db: Database, ruleset_id: str, layer: str) -> dict[str, Any]:
    who = await directory(db)
    cat_list = await catalog(request)
    cat = titles(cat_list)
    rs = await api(request, "GET", f"/rulesets/{seg(ruleset_id)}")
    kind, scope_id = parse_layer(layer)
    selected = "all" if kind == "all" else f"{kind}:{scope_id}"
    rules = list(rs.get("rules") or [])
    here = [
        r
        for r in rules
        if r["scope_kind"] == kind and (kind == "all" or r.get("scope_id") == scope_id)
    ]
    return {
        "rs": {
            "id": rs["id"],
            "name": rs["name"],
            "description": rs.get("description") or "",
            "is_default": bool(rs.get("is_default")),
        },
        "layer": selected,
        "layer_name": scope_label(kind, scope_id, who),
        "layer_kind": SCOPE_NAMES[kind],
        "tree": tree(rules, who, selected),
        "rules": describe_rules(here, cat, who),
        "catalog": cat_list,
        "schedules": [
            {
                **s,
                "line": schedule_line(s, who),
                "target_name": target_label(s.get("target", "all"), who),
            }
            for s in rs.get("schedules") or []
        ],
        "targets": targets(who),
        "agents": [(k, v["name"]) for k, v in who["agents"].items()],
        "days": [(d, DAY_NAMES[d]) for d in DAYS],
        "tz": TZ,
        "owner_note": OWNER_NOTE,
    }


async def affects(
    request: Request,
    db: Database,
    scope_kind: str,
    scope_id: str | None,
    conditions: Mapping[str, str],
) -> dict[str, Any]:
    body: dict[str, Any] = {"scope_kind": scope_kind}
    if scope_id:
        body["scope_id"] = scope_id
    if conditions:
        body["conditions"] = dict(conditions)
    got = await api(request, "POST", "/affects", json=body)
    who = await directory(db)
    names = [who["agents"].get(a, {}).get("name", a) for a in got.get("agents") or []]
    return {
        "count": int(got.get("count") or 0),
        "names": names[:12],
        "more": max(0, len(names) - 12),
    }


async def reach_of(
    request: Request, db: Database, rules: list[dict[str, Any]], target: str
) -> dict[str, Any]:
    """Which agents the layers of these rules reach, within the target (all | team:<id>). One /affects call per layer."""

    async def layer(kind: str, scope_id: str | None, conditions: Mapping[str, str]) -> set[str]:
        body: dict[str, Any] = {"scope_kind": kind}
        if scope_id:
            body["scope_id"] = scope_id
        if conditions:
            body["conditions"] = dict(conditions)
        return set((await api(request, "POST", "/affects", json=body)).get("agents") or [])

    asked: set[tuple[Any, ...]] = set()
    reached: set[str] = set()
    for r in rules:
        conditions = r.get("conditions") or {}
        key = (r["scope_kind"], r.get("scope_id"), tuple(sorted(conditions.items())))
        if key not in asked:
            asked.add(key)
            reached |= await layer(r["scope_kind"], r.get("scope_id"), conditions)
    if reached and target != "all":
        reached &= await layer("team", target.removeprefix("team:"), {})
    who = await directory(db)
    names = [who["agents"].get(a, {}).get("name", a) for a in sorted(reached)]
    return {"count": len(names), "names": names[:12], "more": max(0, len(names) - 12)}


def _lines(
    rules: list[dict[str, Any]], cat: Mapping[str, Any], who: Mapping[str, Any]
) -> list[str]:
    return [
        f"{r['chip']} ({r['scope']}{'; ' + r['where'] if r['where'] else ''}){' · locked floor' if r.get('locked') else ''}"
        for r in describe_rules(rules, cat, who)
    ]


async def _rulesets(request: Request) -> dict[str, dict[str, Any]]:
    got = (await api(request, "GET", "/rulesets")).get("rulesets") or []
    return {rs["id"]: rs for rs in got}


async def switch_preview(
    request: Request, db: Database, target: str, ruleset_id: str | None
) -> dict[str, Any]:
    """What a switch of `target` to `ruleset_id` (None = back to default) starts and stops, and whom it reaches."""
    who = await directory(db)
    cat = titles(await catalog(request))
    rulesets = await _rulesets(request)
    mode = None
    if ruleset_id is not None:
        mode = rulesets.get(ruleset_id)
        if mode is None:
            raise ApiError(404, "No such preset.")
        if mode.get("is_default"):
            mode = None
    activations = (await api(request, "GET", "/activations")).get("activations") or []
    ending = [
        rulesets[a["ruleset"]]
        for a in activations
        if a["target"] == target
        and a["ruleset"] in rulesets
        and (mode is None or a["ruleset"] != mode["id"])
    ]
    starts = list(mode.get("rules") or []) if mode else []
    stops = [r for rs in ending for r in rs.get("rules") or []]
    name = (
        mode["name"]
        if mode
        else next((r["name"] for r in rulesets.values() if r.get("is_default")), "Default")
    )
    return {
        "what": f"Switch {target_label(target, who)} to {name}",
        "reach": await reach_of(request, db, starts + stops, target),
        "changes": [
            (title, lines)
            for title, lines in (
                (f"Starts ({name})", _lines(starts, cat, who)),
                (f"Stops ({', '.join(rs['name'] for rs in ending)})", _lines(stops, cat, who)),
            )
            if lines
        ],
        "empty": "No rule starts or stops for this target.",
    }


async def schedule_preview(
    request: Request, db: Database, ruleset_id: str, window: Mapping[str, Any]
) -> dict[str, Any]:
    who = await directory(db)
    cat = titles(await catalog(request))
    mode = await api(request, "GET", f"/rulesets/{seg(ruleset_id)}")
    rules = list(mode.get("rules") or [])
    line = schedule_line({**window, "enabled": True}, who)
    on = bool(window.get("enabled"))
    return {
        "what": f"Save the window “{line}” for {mode['name']}",
        "reach": await reach_of(request, db, rules, window["target"]),
        "changes": [(f"While the window is open ({mode['name']})", _lines(rules, cat, who))]
        if rules
        else [],
        "empty": f"{mode['name']} has no rules yet.",
        "off": ""
        if on
        else "The window is saved switched off: nothing changes until it is enabled.",
    }


async def pill(request: Request, db: Database) -> list[dict[str, Any]]:
    activations = list((await api(request, "GET", "/activations")).get("activations") or [])
    if not activations:
        return []
    return active_rows(activations, await directory(db))
