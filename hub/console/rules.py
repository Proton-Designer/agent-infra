"""R3: the data behind the Rules screens.

Everything is read and changed through the owner API under /v1/rules (the contract), called in-process with the owner's own
cookie, so validation and audit happen once, in the backend. `app.state.rules_api` replaces the caller (tests use a fake).
Names, notes and violation details are untrusted text: Jinja autoescapes them and none of them is ever marked safe."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx
from fastapi import Request

from hub.agents.label import owner_label, short_labels
from hub.console import timefmt
from hub.dashboard import auth
from hub.db.conn import Database
from hub.db.util import now as now_iso
from hub.rules.schedule import Window
from hub.rules.service import platform_of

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
    "team_role": "Team role",
    "agent": "Agent",
}
ENFORCEMENT = {
    "tools": ("Enforced by hub", "The hub's hooks refuse it at the agent's tools"),
    "hub": ("Enforced by hub", "The hub itself applies it"),
    "net": ("Safety net", "The agent is told, and the hub acts or flags when it is missed"),
    "reminder": ("Reminder only", "The agent is told; nothing blocks it"),
    "na": ("n/a", "Does not apply on this platform"),
}
OWNER_NOTE = (
    "A change made by hand wins until its end time, or until the next scheduled start or end for that target, "
    "whichever comes first."
)
ROLE_KEYS = ("lead", "manager", "engineer", "reviewer", "researcher", "custom")  # the backend's
PLURALS = {k: f"{k}s" for k in ROLE_KEYS if k != "custom"} | {"custom": "custom roles"}
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,63}$")
UNITS = {"compact_at_pct": "%", "report_max_lines": " lines"}  # after the number in a value pill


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
        "SELECT id, display_name, kind, wake, (expires_at IS NOT NULL AND expires_at <= ?) AS expired "
        "FROM agents WHERE revoked_at IS NULL AND kind NOT IN ('human','system') ORDER BY id",
        (now_iso(),),
    ):
        raw = r["display_name"]
        agents[r["id"]] = {
            "raw": raw,
            "name": owner_label(r["id"], raw),
            "platform": platform_of(r["id"], r["kind"], r["wake"]),
            "expired": bool(r["expired"]),  # still listed by name, never counted
        }
    roles = [
        r["role"]
        for r in await db.fetchall(
            "SELECT role_key AS role FROM team_members WHERE removed_at IS NULL "
            "UNION SELECT name FROM roles ORDER BY 1"
        )
    ]
    archived = {
        r["id"]: f"{r['name']} (archived)"
        for r in await db.fetchall("SELECT id, name FROM teams WHERE status='archived'")
    }
    members: dict[str, list[tuple[str, str]]] = {}
    for r in await db.fetchall(
        "SELECT team_id, agent_id, role_key FROM team_members WHERE removed_at IS NULL "
        "ORDER BY team_id, role_key<>'lead', role_key, agent_id"
    ):
        if r["agent_id"] in agents:
            members.setdefault(r["team_id"], []).append((r["agent_id"], r["role_key"]))
    of: dict[str, list[str]] = {}  # agent -> the names of its teams
    for team_id, name in teams.items():
        for agent, _ in members.get(team_id, []):
            of.setdefault(agent, []).append(name)
    for agent, short in short_labels(
        {a: (v["raw"], of.get(a, [])) for a, v in agents.items()}
    ).items():
        agents[agent] |= {"short": short, "teams": of.get(agent, [])}
    holders: dict[str, set[str]] = {}
    for r in await db.fetchall("SELECT role, agent_id FROM role_holders"):
        holders.setdefault(r["role"], set()).add(r["agent_id"])
    return {
        "holders": holders,
        "teams": teams,
        "agents": agents,
        "roles": roles,
        "archived": archived,
        "members": members,
    }


def scope_label(kind: str, scope_id: str | None, who: Mapping[str, Any]) -> str:
    if kind == "all":
        return "Everyone"
    key = scope_id or ""
    if kind == "platform":
        return PLATFORMS.get(key, key)
    if kind == "team":
        return team_name(key, who)
    if kind == "agent":
        return who["agents"].get(key, {}).get("name", key)
    if kind == "team_role":
        team, _, role = key.partition(":")
        return f"{team_name(team, who)} · {role_plural(role).capitalize()}"
    return f"Role: {key}"


def team_name(team_id: str, who: Mapping[str, Any]) -> str:
    return who["teams"].get(team_id) or who["archived"].get(team_id, team_id)


def role_plural(role: str) -> str:
    return PLURALS.get(role, f"role {role}")


def short_name(agent_id: str, who: Mapping[str, Any]) -> str:
    return who["agents"].get(agent_id, {}).get("short", agent_id)


def add_to(kind: str, scope_id: str | None, who: Mapping[str, Any]) -> str:
    """The layer a new rule goes to, named so that one team, its leads, one role and one agent cannot be confused."""
    if kind == "role":
        return f"role {scope_id} in all teams"
    if kind == "agent":
        return short_name(scope_id or "", who)
    return scope_label(kind, scope_id, who)


def who_line(kind: str, scope_id: str | None, who: Mapping[str, Any]) -> str:
    """One short line under the layer's title: whom a rule set here is about today, as a count. Never a list of agents."""
    key = scope_id or ""
    # an expired agent runs under no rule: not counted (the affects-N confirm leaves it out too)
    live = {a for a, v in who["agents"].items() if not v.get("expired")}
    if kind == "agent":
        gone = key in who["agents"] and key not in live
        return (
            f"Applies to {short_name(key, who)} only{' (expired, so none today)' if gone else ''}."
        )
    if kind == "all":
        said, count = "every agent", len(live)
    elif kind == "platform":
        said = f"every agent on {PLATFORMS.get(key, key)}"
        count = sum(who["agents"][a]["platform"] == key for a in live)
    elif kind == "team":
        said = f"every member of {team_name(key, who)}"
        count = sum(a in live for a, _ in who["members"].get(key, []))
    elif kind == "team_role":
        team, _, role = key.partition(":")
        name = team_name(team, who)
        said = (
            f"the members of {name} in a custom role only"
            if role == "custom"
            else f"the {role_plural(role)} of {name} only"
        )
        count = sum(r == role and a in live for a, r in who["members"].get(team, []))
    else:
        said = f"every agent with the role {key}, in any team"
        held = {a for m in who["members"].values() for a, r in m if r == key}
        count = len((held | who["holders"].get(key, set())) & live)
    return f"Applies to {said} ({count or 'none today'})."


def target_label(target: str, who: Mapping[str, Any]) -> str:
    if target == "all":
        return "everyone"
    team = target.removeprefix("team:")
    return who["teams"].get(team) or who["archived"].get(team, team)


def targets(who: Mapping[str, Any]) -> list[tuple[str, str]]:
    return [("all", "Everyone"), *((f"team:{i}", n) for i, n in who["teams"].items())]


STALE = "That layer or target is not valid or no longer exists. Nothing changed; reload the page."


def exact_layer(layer: str) -> tuple[str, str | None] | None:
    """`all` or `<kind>:<id>`, exactly; None for anything else. A write must never turn a bad layer into everyone."""
    if layer == "all":
        return "all", None
    kind, _, scope_id = layer.partition(":")
    if kind == "all" or kind not in SCOPE_NAMES:
        return None
    parts = scope_id.split(":") if kind == "team_role" else [scope_id]
    if len(parts) != (2 if kind == "team_role" else 1) or not all(map(ID_RE.match, parts)):
        return None
    return kind, scope_id


def exact_target(target: str) -> bool:
    return target == "all" or (target.startswith("team:") and bool(ID_RE.match(target[5:])))


def _at(rule: Mapping[str, Any], kind: str, scope_id: str | None) -> bool:
    return rule["scope_kind"] == kind and (kind == "all" or rule.get("scope_id") == scope_id)


def _exists(kind: str, scope_id: str | None, who: Mapping[str, Any]) -> bool:
    if kind == "all":
        return True
    if kind == "team_role":
        team, _, role = (scope_id or "").partition(":")
        return team in who["teams"] and role in ROLE_KEYS  # only a membership role can match
    known = {
        "platform": PLATFORMS,
        "team": who["teams"],
        "role": {*who["roles"], *ROLE_KEYS},
        "agent": who["agents"],
    }
    return scope_id in known[kind]


async def write_layer(
    request: Request, db: Database, ruleset_id: str, layer: str, rule_id: str = ""
) -> tuple[str, str | None, dict[str, Any] | None]:
    """(scope_kind, scope_id, the rule being changed) for a write from the editor. Raises 400 for a layer that is
    malformed or gone, or a rule that is not in that layer (any more)."""
    got = exact_layer(layer)
    if got is None:
        raise ApiError(400, STALE)
    kind, scope_id = got
    rules = list((await api(request, "GET", f"/rulesets/{seg(ruleset_id)}")).get("rules") or [])
    if rule_id:
        mine = next((r for r in rules if r["id"] == rule_id and _at(r, kind, scope_id)), None)
        if mine is None:
            raise ApiError(400, STALE)
        return kind, scope_id, mine
    # a layer whose team or agent is gone stays usable only while this preset still has rules there to clean up
    if not _exists(kind, scope_id, await directory(db)) and not any(
        _at(r, kind, scope_id) for r in rules
    ):
        raise ApiError(400, STALE)
    return kind, scope_id, None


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
    tz = "" if s.get("tz", timefmt.zone_name()) == timefmt.zone_name() else f" ({s.get('tz')})"
    off = "" if s.get("enabled") else " · off"
    return f"{when} {clock(start)} – {clock(end)}{tz} · {target_label(s.get('target', 'all'), who)}{off}"


def when_text(ts: str | None) -> str:
    return timefmt.w12(ts) if ts else ""


def until_of(raw: str, now: datetime | None = None) -> str | None:
    """The 'until' box: a date-time in the console's zone (HUB_WAKE_TIMEZONE), or empty. Returns UTC ISO."""
    if not raw.strip():
        return None
    try:
        local = datetime.fromisoformat(raw.strip())
    except ValueError as e:
        raise ApiError(422, "Enter the end as a date and time.") from e
    at = local.replace(tzinfo=local.tzinfo or ZoneInfo(timefmt.zone_name())).astimezone(UTC)
    now = now or datetime.now(UTC)
    if at <= now:
        raise ApiError(422, "The end time is in the past.")
    if at > now + timedelta(days=366):
        raise ApiError(422, "The end time is more than a year away.")
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


def slug(name: str) -> str:
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", ascii_name.lower()).strip("-")[:40].strip("-")


def fallback_slug(name: str) -> str:
    """For a reminder typed in a script with no ASCII letters (Hindi, Urdu): stable per wording. No letters at all: ""."""
    if not any(c.isalnum() for c in name):
        return ""
    return "reminder-" + hashlib.sha256(name.strip().encode()).hexdigest()[:8]


def parse_value(key: str, raw: str, cat: Mapping[str, Any]) -> Any:
    """The form's string as the catalog's type. The backend validates again."""
    raw = raw.replace("\r\n", "\n").strip()  # a form sends a textarea's line breaks as CR LF
    if key.startswith("custom:"):
        if len(raw) > 500:
            raise ApiError(422, "At most 500 characters.")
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
def pill_text(key: str, value: Any) -> str:
    """The value as a rule row shows it: on/off, "55%", "5 lines"; a custom rule's text is its note line, not a pill."""
    if key.startswith("custom:"):
        return "reminder"
    return value_text(value) + (UNITS.get(key, "") if not isinstance(value, bool) else "")


def describe_rules(
    rules: list[dict[str, Any]], cat: Mapping[str, Any], who: Mapping[str, Any]
) -> list[dict[str, Any]]:
    return [
        {
            **r,
            "title": rule_title(r["rule_key"], cat),
            "shown": value_text(r["value"]),
            "pill": pill_text(r["rule_key"], r["value"]),
            "custom": r["rule_key"].startswith("custom:"),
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


def scope_bar(rules: list[dict[str, Any]], who: Mapping[str, Any]) -> dict[str, Any]:
    """Every layer a rule can be for, in groups, for the "Applies to" choice. A layer that has a rule is always offered, even
    when its team or agent is gone, so every rule can be reached."""
    used = dict.fromkeys(layer_of(r) for r in rules)  # layers that must be offered

    def node(layer: str, label: str, team: str = "") -> dict[str, Any]:
        return {"layer": layer, "label": label, "team": team}

    def of_kind(kind: str) -> list[str]:
        return [k.removeprefix(f"{kind}:") for k in used if k.startswith(f"{kind}:")]

    def agent_node(agent_id: str, team: str = "") -> dict[str, Any]:
        return node(f"agent:{agent_id}", short_name(agent_id, who), team)

    def team(team_id: str) -> dict[str, Any]:
        members = who["members"].get(team_id, [])
        prefix = f"team_role:{team_id}:"
        # leads and engineers always; any other role a member has, or that still has a rule here
        roles = dict.fromkeys(["lead", "engineer", *(role for _, role in members)])
        roles.update(dict.fromkeys(k.removeprefix(prefix) for k in used if k.startswith(prefix)))
        return {
            "id": team_id,
            "name": team_name(team_id, who),
            "nodes": [
                node(f"team:{team_id}", "Whole team"),
                *(node(prefix + r, role_plural(r).capitalize()) for r in roles),
            ],
            "members": [agent_node(a) for a, _ in members],
        }

    team_ids = dict.fromkeys(
        [*who["teams"], *of_kind("team"), *(k.partition(":")[0] for k in of_kind("team_role"))]
    )
    agents = who["agents"]
    solo = [a for a, v in agents.items() if not v["teams"]]
    solo += [a for a in of_kind("agent") if a not in agents]  # gone, with rules still here
    joined = [a for a, v in agents.items() if v["teams"]]
    return {
        "everyone": node("all", "Everyone"),
        "platforms": [node(f"platform:{k}", v) for k, v in PLATFORMS.items()],
        "teams": [team(t) for t in team_ids],
        "roles": [node(f"role:{r}", r) for r in dict.fromkeys([*who["roles"], *of_kind("role")])],
        "agents": [agent_node(a) for a in solo]
        + [agent_node(a, ", ".join(agents[a]["teams"])) for a in joined],
    }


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
                "pill": pill_text(r["key"], r.get("value")),
                "text": value_text(r.get("value")) if r["key"].startswith("custom:") else "",
                "scope_kind": src.get("scope_kind", "all"),
                "scope_id": src.get("scope_id"),
                "ruleset_id": ruleset,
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


async def inherited(
    request: Request, db: Database, ruleset_id: str, agent_id: str
) -> tuple[list[dict[str, Any]], str]:
    """What is in force for one agent that does not come from this layer's own rules: (rows, why there are none to show).
    Each row says where it comes from: another preset by name, else the layer."""
    try:
        got = await effective(request, db, agent_id)
    except ApiError as e:
        return [], e.message
    who = await directory(db)
    rows = []
    for r in got["rows"]:
        if (r["ruleset_id"], r["scope_kind"], r["scope_id"]) == (ruleset_id, "agent", agent_id):
            continue
        kind, scope_id = r["scope_kind"], r["scope_id"]
        label = scope_label(kind, scope_id, who)
        if kind == "platform":
            label = f"Platform: {PLATFORMS.get(scope_id or '', scope_id)}"
        elif kind == "agent":
            label = "this agent"
        if r["ruleset_id"] != got["default_id"]:
            source = f"from preset {r['ruleset']}" + ("" if kind == "all" else f" ({label})")
        else:
            source = f"from {label}"
        rows.append({**r, "source": source})
    return rows, ""


MORE = ("always", "exceptions", "violations")  # the left list's fixed items, after the presets
VIOLATION_CAP = 300
GROUP_ROWS = 20  # one violation group opens to its newest entries only


def layer_of(rule: Mapping[str, Any]) -> str:
    return "all" if rule["scope_kind"] == "all" else f"{rule['scope_kind']}:{rule.get('scope_id')}"


def sched_words(ruleset: Mapping[str, Any], who: Mapping[str, Any]) -> str:
    """The one line under a preset's name in the left list: when it runs."""
    if ruleset.get("is_default"):
        return "always underneath"
    lines = [schedule_line(s, who) for s in ruleset.get("schedules") or []]
    if not lines:
        return "no schedule"
    return lines[0] + (f" (+{len(lines) - 1} more)" if len(lines) > 1 else "")


def violation_groups(
    seen: list[dict[str, Any]], cat: Mapping[str, Any], who: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """Violations grouped by rule and agent: how many, when last; the entries (with their detail text) one click deeper."""
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for v in seen:  # newest first
        key = (v["agent_id"], v["rule_key"])
        g = groups.get(key)
        if g is None:
            g = groups[key] = {
                "who": who["agents"].get(v["agent_id"], {}).get("name", v["agent_id"]),
                "agent_id": v["agent_id"],
                "title": rule_title(v["rule_key"], cat),
                "count": 0,
                "at": v.get("at"),
                "when": when_text(v.get("at")),
                "entries": [],
            }
        g["count"] += 1
        if len(g["entries"]) < GROUP_ROWS:
            g["entries"].append(
                {
                    "at": v.get("at"),
                    "when": when_text(v.get("at")),
                    "detail": v.get("detail") or "",
                    "source": v.get("source") or "",
                }
            )
    return sorted(groups.values(), key=lambda g: g["at"] or "", reverse=True)


async def page(request: Request, db: Database, item: str = "", layer: str = "") -> dict[str, Any]:
    """Everything the Rules screen shows: the left list (presets, then Always on, Exceptions, Violations) and the pane of
    the selected item. `layer` (a preset's pane only) narrows its table to the rules of one layer."""
    who = await directory(db)
    cat_list = await catalog(request)
    cat = titles(cat_list)
    rulesets = list((await api(request, "GET", "/rulesets")).get("rulesets") or [])
    activations = list((await api(request, "GET", "/activations")).get("activations") or [])
    seen = list(
        (await api(request, "GET", "/violations", params={"limit": VIOLATION_CAP})).get(
            "violations"
        )
        or []
    )
    floors, mode_floors, exceptions = [], [], []
    for rs in rulesets:
        for r in describe_rules(list(rs.get("rules") or []), cat, who):
            r = {**r, "ruleset_name": rs["name"], "is_default": bool(rs.get("is_default"))}
            if r.get("locked"):
                (floors if r["is_default"] else mode_floors).append(r)
            elif r["scope_kind"] in ("agent", "role", "team_role"):
                exceptions.append(r)
    default = next((rs for rs in rulesets if rs.get("is_default")), None)
    default_name = default["name"] if default else "Default"
    ids = {rs["id"] for rs in rulesets}
    stale = bool(item) and item not in ids and item not in MORE
    if item not in ids and item not in MORE:
        item = default["id"] if default else ""
    live_now = active_rows(activations, who)
    live_names = list(dict.fromkeys(a["name"] for a in live_now))
    cards = [
        {
            "id": rs["id"],
            "name": rs["name"],
            "is_default": bool(rs.get("is_default")),
            "live": bool(rs.get("active_targets")) or rs["name"] in live_names,
            "sub": f"{sched_words(rs, who)} · {len(rs.get('rules') or [])} rule"
            + ("" if len(rs.get("rules") or []) == 1 else "s"),
        }
        for rs in rulesets
    ]
    # the default is always in force; a preset is "Active" while a switch or schedule has it on
    for c in cards:
        c["active"] = c["is_default"] and not live_names or c["live"]
    data: dict[str, Any] = {
        "item": item,
        "bad_item": stale,
        "presets": cards,
        "in_force": (" + ".join(live_names) if live_names else default_name),
        "default_name": default_name,
        "default_id": default["id"] if default else "",
        "modes": [(rs["id"], rs["name"]) for rs in rulesets if not rs.get("is_default")],
        "live_now": live_now,
        "targets": targets(who),
        "floors": floors,
        "mode_floors": mode_floors,
        "exceptions": exceptions,
        "n_locked": len(floors) + len(mode_floors),
        "n_violations": len(seen),
        "violation_groups": violation_groups(seen, cat, who) if item == "violations" else [],
        "owner_note": OWNER_NOTE,
        "tz": timefmt.zone_name(),
        "layer": "",
    }
    if item in ids:
        data.update(await pane(request, db, who, cat_list, item, layer))
    return data


async def pane(
    request: Request,
    db: Database,
    who: Mapping[str, Any],
    cat_list: list[dict[str, Any]],
    ruleset_id: str,
    layer: str,
) -> dict[str, Any]:
    """One preset: its rules table (every layer, or only the one asked for), the add form, its windows."""
    cat = titles(cat_list)
    rs = await api(request, "GET", f"/rulesets/{seg(ruleset_id)}")
    rules = list(rs.get("rules") or [])
    got = exact_layer(layer) if layer else None
    kind, scope_id = got or ("all", None)
    filtered = bool(layer)
    gone = filtered and (
        got is None
        or not (_exists(kind, scope_id, who) or any(_at(r, kind, scope_id) for r in rules))
    )
    if gone:
        filtered = False
        kind, scope_id = "all", None
    selected = "all" if kind == "all" else f"{kind}:{scope_id}"
    shown = [r for r in rules if _at(r, kind, scope_id)] if filtered else rules
    shown.sort(key=lambda r: list(SCOPE_NAMES).index(r["scope_kind"]))  # stable: Everyone first
    below: list[dict[str, Any]] = []
    below_why = ""
    agent_layer = filtered and kind == "agent" and scope_id in who["agents"]
    if agent_layer:
        below, below_why = await inherited(request, db, rs["id"], scope_id or "")
    bar = scope_bar(rules, who)
    options: list[tuple[str, list[tuple[str, str]]]] = [
        ("Everyone", [("all", "Everyone")]),
        ("Platforms", [(n["layer"], n["label"]) for n in bar["platforms"]]),
    ]
    for t in bar["teams"]:
        options.append(
            (
                f"Team {t['name']}",
                [(n["layer"], n["label"]) for n in t["nodes"]]
                + [(n["layer"], f"{n['label']} (member)") for n in t["members"]],
            )
        )
    options.append(("Roles (all teams)", [(n["layer"], n["label"]) for n in bar["roles"]]))
    options.append(("Agents", [(n["layer"], n["label"]) for n in bar["agents"]]))
    seen_layers: set[str] = set()
    for _, group in options:  # an agent in a team is offered once, under the team
        group[:] = [o for o in group if not (o[0] in seen_layers or seen_layers.add(o[0]))]
    rows = describe_rules(shown, cat, who)
    for r in rows:
        r["layer"] = layer_of(r)
    return {
        "bad_layer": bool(gone),
        "agent_layer": bool(agent_layer),
        "inherited": below,
        "inherited_why": below_why,
        "filtered": filtered,
        "layer": selected if filtered else "",
        "layer_id": scope_id if kind == "agent" else "",
        "layer_name": short_name(scope_id or "", who)
        if kind == "agent"
        else scope_label(kind, scope_id, who),
        "who_line": who_line(kind, scope_id, who),
        "add_layer": selected,
        "add_to": add_to(kind, scope_id, who),
        "apply_options": [(label, group) for label, group in options if group],
        # only when the table is one layer: what it already sets there is not offered again by the add search
        "taken": [
            r["rule_key"]
            for r in rules
            if filtered and _at(r, kind, scope_id) and not any((r.get("conditions") or {}).values())
        ],
        "rs": {
            "id": rs["id"],
            "name": rs["name"],
            "description": rs.get("description") or "",
            "is_default": bool(rs.get("is_default")),
        },
        "rules": rows,
        "catalog": cat_list,
        "schedules": [
            {
                **s,
                "line": schedule_line(s, who),
                # its own target is always among the choices, so saving never quietly moves it to Everyone
                "targets": targets(who)
                if s.get("target", "all") in dict(targets(who))
                else [*targets(who), (s["target"], target_label(s["target"], who))],
            }
            for s in rs.get("schedules") or []
        ],
        "days": [(d, DAY_NAMES[d]) for d in DAYS],
    }


async def affects(
    request: Request,
    db: Database,
    scope_kind: str,
    scope_id: str | None,
    conditions: Mapping[str, str],
    locked: bool = False,
) -> dict[str, Any]:
    """Whom one rule at this layer reaches (a lock also reaches agents whose repo or machine the hub does not know)."""
    body: dict[str, Any] = {"scope_kind": scope_kind}
    if scope_id:
        body["scope_id"] = scope_id
    if conditions:
        body["conditions"] = dict(conditions)
    if locked:
        body["locked"] = True
    got = await api(request, "POST", "/affects", json=body)
    return _reach(got, await directory(db))


def _reach(got: Mapping[str, Any], who: Mapping[str, Any]) -> dict[str, Any]:
    names = [who["agents"].get(a, {}).get("name", a) for a in got.get("agents") or []]
    return {
        "count": int(got.get("count") or 0),
        "names": names[:12],
        "more": max(0, len(names) - 12),
    }


def _changes(got: Mapping[str, Any]) -> list[tuple[str, list[str]]]:
    """The switch preview's resolved differences as sentences, grouped by what happens."""
    lines: dict[str, list[str]] = {"starts": [], "changes": [], "stops": []}
    for c in got.get("changes") or []:
        n = int(c.get("agents") or 0)
        count = f"({n} agent{'' if n == 1 else 's'})"
        if c["kind"] == "starts":
            said = f"{c['title']}: {value_text(c['after'])} {count}"
        elif c["kind"] == "stops":
            said = f"{c['title']}: {value_text(c['before'])} {count}"
        else:
            before, after = value_text(c["before"]), value_text(c["after"])
            what = f"{before} → {after}" if before != after else f"{after}, lock changes"
            said = f"{c['title']}: {what} {count}"
        lines.setdefault(c["kind"], []).append(said)
    names = {"starts": "Starts", "changes": "Changes", "stops": "Stops"}
    return [(names[k], v) for k, v in lines.items() if v]


async def _would_change(
    request: Request, db: Database, target: str, ruleset_id: str | None
) -> dict[str, Any]:
    got = await api(
        request, "POST", "/preview-switch", json={"target": target, "ruleset": ruleset_id}
    )
    changes = _changes(got)
    return {
        "reach": _reach(got, await directory(db)),
        "changes": changes,
        "empty": "" if changes else "No agent's rules would differ from what is in force now.",
    }


async def switch_preview(
    request: Request, db: Database, target: str, ruleset_id: str | None
) -> dict[str, Any]:
    """What a switch of `target` to `ruleset_id` (None = back to default) would change, as the backend resolves it."""
    who = await directory(db)
    rulesets = list((await api(request, "GET", "/rulesets")).get("rulesets") or [])
    default = next((r["name"] for r in rulesets if r.get("is_default")), "Default")
    name = default
    if ruleset_id is not None:
        found = [r for r in rulesets if r["id"] == ruleset_id]
        if not found:
            raise ApiError(404, "No such preset.")
        name = found[0]["name"]
    return {
        "what": f"Switch {target_label(target, who)} to {name}",
        **await _would_change(request, db, target, ruleset_id),
    }


async def schedule_preview(
    request: Request, db: Database, ruleset_id: str, window: Mapping[str, Any]
) -> dict[str, Any]:
    who = await directory(db)
    mode = await api(request, "GET", f"/rulesets/{seg(ruleset_id)}")
    line = schedule_line({**window, "enabled": True}, who)
    on = bool(window.get("enabled"))
    got = await _would_change(request, db, window["target"], ruleset_id)
    return {
        "what": f"Save the window “{line}” for {mode['name']}",
        **got,
        "when": f"While the window is open, compared with what is in force now ({mode['name']}):",
        "off": ""
        if on
        else "The window is saved switched off: nothing changes until it is enabled.",
    }


async def rule_removal(
    request: Request, db: Database, ruleset: Mapping[str, Any], rule: Mapping[str, Any]
) -> dict[str, Any]:
    """The confirm before one rule goes: who is at its layer (as when it was added) and what stops."""
    who = await directory(db)
    cat = titles(await catalog(request))
    shown = describe_rules([dict(rule)], cat, who)[0]
    reach = await affects(
        request,
        db,
        rule["scope_kind"],
        rule.get("scope_id"),
        rule.get("conditions") or {},
        bool(rule.get("locked")),
    )
    off = not ruleset.get("is_default") and not ruleset.get("active_targets")
    lock = " · locked floor" if rule.get("locked") else ""
    return {
        "what": f"Remove “{shown['chip']}” from {ruleset['name']}",
        "reach": reach,
        "changes": [("Stops", [f"{shown['chip']} ({shown['scope']}){lock}"])],
        "off": f"{ruleset['name']} is not on now: this matters the next time it is switched on."
        if off
        else "",
    }


async def find_rule(request: Request, rule_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """(ruleset, rule) for one rule id, wherever it is."""
    for ruleset in (await _rulesets(request)).values():
        for rule in ruleset.get("rules") or []:
            if rule["id"] == rule_id:
                return ruleset, rule
    raise ApiError(404, "That rule is no longer there.")


async def _rulesets(request: Request) -> dict[str, dict[str, Any]]:
    got = (await api(request, "GET", "/rulesets")).get("rulesets") or []
    return {r["id"]: r for r in got}


async def schedule_removal(
    request: Request, db: Database, ruleset_id: str, schedule_id: str
) -> dict[str, Any]:
    """The confirm before a window goes. An open window ends at once; a later one just no longer happens."""
    who = await directory(db)
    mode = (await _rulesets(request)).get(ruleset_id)
    window = next((s for s in (mode or {}).get("schedules") or [] if s["id"] == schedule_id), None)
    if mode is None or window is None:
        raise ApiError(400, STALE)
    target = window["target"]
    active = (await api(request, "GET", "/activations")).get("activations") or []
    here = [a for a in active if a["target"] == target]
    open_now = any(
        a["ruleset"] == ruleset_id and a.get("source") == "schedule" for a in here
    ) and _contains(window)
    line = schedule_line(window, who)
    out: dict[str, Any] = {"what": f"Remove the window “{line}” from {mode['name']}", "off": ""}
    if open_now:
        out.update(await _would_change(request, db, target, None))
        out["when"] = (
            f"This window is open now: removing it ends {mode['name']} for {target_label(target, who)} at once."
        )
    elif window.get("enabled"):
        out.update(await _would_change(request, db, target, ruleset_id))
        out["when"] = "What stops happening: at these times the window would no longer do this."
    else:
        out.update(
            reach=_reach({}, who), changes=[], empty="The window is switched off: nothing changes."
        )
    if any(a.get("source") == "manual" for a in here):
        out["off"] = (
            "A switch made by hand for this target may now last longer: this window no longer ends it."
        )
    return out


def _contains(window: Mapping[str, Any]) -> bool:
    days = frozenset(DAYS.index(d) for d in window.get("days") or [] if d in DAYS)
    try:
        got = Window(days, window["start"], window["end"], window.get("tz") or timefmt.zone_name())
    except ValueError:
        return False
    return got.contains(datetime.now(UTC))


async def preset_removal(request: Request, db: Database, ruleset_id: str) -> dict[str, Any]:
    """The confirm before a preset goes: what stops now wherever it is on, and what is deleted with it."""
    who = await directory(db)
    cat = titles(await catalog(request))
    mode = (await _rulesets(request)).get(ruleset_id)
    if mode is None:
        raise ApiError(404, "No such preset.")
    reached: set[str] = set()
    changes: list[tuple[str, list[str]]] = []
    for target in mode.get("active_targets") or []:
        got = await api(
            request, "POST", "/preview-switch", json={"target": target, "ruleset": None}
        )
        reached |= set(got.get("agents") or [])
        lines = [f"{title}: {line}" for title, group in _changes(got) for line in group]
        changes.append(
            (f"Stops now for {target_label(target, who)}", lines or ["No agent's rules differ."])
        )
    gone = [
        r["chip"] + f" ({r['scope']})"
        for r in describe_rules(list(mode.get("rules") or []), cat, who)
    ]
    gone += [f"Window: {schedule_line(s, who)}" for s in mode.get("schedules") or []]
    if gone:
        changes.append(("Deleted with it", gone))
    return {
        "what": f"Delete the preset {mode['name']}",
        "reach": _reach({"count": len(reached), "agents": sorted(reached)}, who),
        "changes": changes,
        "off": ""
        if mode.get("active_targets")
        else "It is not on now: no agent's rules change today.",
    }


async def pill_rows(request: Request, db: Database) -> list[dict[str, Any]]:
    """`pill` for a page's own header: an unreachable rules API draws nothing, never a broken page."""
    try:
        return await pill(request, db)
    except ApiError:
        return []


async def pill(request: Request, db: Database) -> list[dict[str, Any]]:
    activations = list((await api(request, "GET", "/activations")).get("activations") or [])
    if not activations:
        return []
    return active_rows(activations, await directory(db))
