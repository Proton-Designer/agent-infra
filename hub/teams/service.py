# pyright: reportOptionalSubscript=false

"""Teams: CRUD, hierarchy, lifecycle intents, member state, links, team room (docs/80-agent-teams-api.md §2).
Permissions are enforced HERE so REST, MCP and the console cannot differ."""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

from hub.agents import alias
from hub.agents import service as agents
from hub.auth.deps import AuthContext
from hub.console import timefmt
from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import new_id, now
from hub.delivery import tasks as dtasks
from hub.machines import service as machines
from hub.rooms.errors import HubError
from hub.rules import guard as rule_locks
from hub.rules import service as rules
from hub.teams import card_folders, cloud_members, directives, identities, provision
from hub.teams import common as cm
from hub.teams import status as team_status

MAX_MEMBERS = 40
HOST_MAX_MEMBERS = (
    24  # hub_teams/spec.py parse_spec refuses a larger team: adding past it would fail on the host
)
MAX_LINKS = 50
LIFECYCLE = {  # action -> allowed from-statuses
    "start": ("stopped", "failed", "provisioning"),
    "stop": ("running", "paused", "failed", "provisioning"),
    "pause": ("running",),
    "resume": ("paused",),
}
DEFAULT_POLICIES: dict[str, Any] = {
    "compaction_lead": {"mode": "percent", "percent": 55},
    "compaction_members": {"mode": "percent", "percent": 55},
    "compaction_mode": "checkpoint_compact",
    "usage_monitor": {"enabled": True, "percent": 95},
    "weekly_guard": {"enabled": False, "percent": 90},
    "permission_mode": "bypass_gate",
    "desktop_control": {"allowed_roles": []},
    "no_subagents": False,  # TASK-248: members of this team cannot start subagents (the Agent tool is denied)
    "max_busy": None,
    "reports_to": {"kind": "owner", "team_id": None},
    "quiet_hours": {"start": "23:00", "end": "07:00"},
    "hard_stop": None,
    "claude_account": "main",  # TEAM-ACCOUNT: a label of HUB_PLAN_ACCOUNTS; the host turns it into its own config folder
}
_ACCOUNT = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def _bad(field: str, msg: str) -> dict[str, str]:
    return {"field": field, "message": msg}


def normalize_policies(p: Any, base: dict[str, Any] | None = None) -> dict[str, Any]:
    """Validate (unknown keys 422) and merge over `base` (defaults). Returns the full policy dict."""
    if p is None:
        p = {}
    if not isinstance(p, dict):
        raise HubError(422, "policies must be an object")
    unknown = sorted(set(p) - set(DEFAULT_POLICIES))
    if unknown:
        raise HubError(422, f"unknown policy keys: {unknown}")
    out = json.loads(json.dumps(base or DEFAULT_POLICIES))
    errs: list[dict[str, str]] = []

    def rng(v: Any, lo: int, hi: int) -> bool:
        return isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi

    for k, v in p.items():
        if k in ("compaction_lead", "compaction_members"):
            modes = (
                ("percent", "task_boundary", "off")
                if k == "compaction_lead"
                else ("percent", "lead", "off")
            )
            if (
                not isinstance(v, dict)
                or v.get("mode", out[k]["mode"]) not in modes
                or set(v) - {"mode", "percent"}
            ):
                errs.append(_bad(k, f"mode one of {modes}, optional percent"))
            elif "percent" in v and not rng(v["percent"], 40, 80):
                errs.append(_bad(k, "percent must be 40-80"))
            else:
                out[k] = {**out[k], **v}
        elif k == "compaction_mode":
            if v not in ("checkpoint_compact", "rotate"):
                errs.append(_bad(k, "checkpoint_compact or rotate"))
            else:
                out[k] = v
        elif k in ("usage_monitor", "weekly_guard"):
            lo, hi = (90, 99) if k == "usage_monitor" else (1, 100)
            if (
                not isinstance(v, dict)
                or set(v) - {"enabled", "percent"}
                or not isinstance(v.get("enabled", True), bool)
            ):
                errs.append(_bad(k, "{enabled, percent}"))
            elif "percent" in v and not rng(v["percent"], lo, hi):
                errs.append(_bad(k, f"percent must be {lo}-{hi}"))
            else:
                out[k] = {**out[k], **v}
        elif k == "permission_mode":
            if v not in ("auto", "default", "accept_edits", "bypass_gate"):
                errs.append(_bad(k, "auto, default, accept_edits or bypass_gate"))
            else:
                out[k] = v
        elif k == "desktop_control":
            roles = v.get("allowed_roles") if isinstance(v, dict) else None
            if (
                not isinstance(roles, list)
                or any(r not in cm.ROLE_KEYS for r in roles)
                or set(v) - {"allowed_roles"}
            ):
                errs.append(_bad(k, "{allowed_roles: [role_key]}"))
            else:
                out[k] = {"allowed_roles": sorted(set(roles))}
        elif k == "no_subagents":
            if not isinstance(v, bool):
                errs.append(_bad(k, "true or false"))
            else:
                out[k] = v
        elif k == "max_busy":
            if v is not None and not rng(v, 1, 8):
                errs.append(_bad(k, "1-8 or null"))
            else:
                out[k] = v
        elif k == "reports_to":
            if (
                not isinstance(v, dict)
                or v.get("kind") not in ("owner", "team", "none")
                or set(v) - {"kind", "team_id"}
            ):
                errs.append(_bad(k, "{kind: owner|team|none, team_id}"))
            elif v["kind"] == "team" and not v.get("team_id"):
                errs.append(_bad(k, "team_id required for kind=team"))
            else:
                out[k] = {"kind": v["kind"], "team_id": v.get("team_id")}
        elif k == "quiet_hours":
            if (
                not isinstance(v, dict)
                or not _HHMM.match(str(v.get("start", "")))
                or not _HHMM.match(str(v.get("end", "")))
            ):
                errs.append(_bad(k, "{start: HH:MM, end: HH:MM}"))
            else:
                out[k] = {"start": v["start"], "end": v["end"]}
        elif k == "claude_account":
            if not isinstance(v, str) or not _ACCOUNT.fullmatch(v):
                errs.append(_bad(k, "the label of a Claude account"))
            else:
                out[k] = v
        elif k == "hard_stop":
            try:
                if v is not None:
                    datetime.fromisoformat(str(v).replace("Z", "+00:00"))
                out[k] = v
            except ValueError:
                errs.append(_bad(k, "ISO time or null"))
    if errs:
        raise HubError(422, {"code": "invalid", "message": "invalid policies", "errors": errs})
    return out


def owner_only_policies(ctx: AuthContext, policies: Any) -> None:
    """TASK-248: `no_subagents` is Ayman's order about how a team runs. Only he sets or unsets it: not a lead, a director,
    hub:teams or any agent token (an owner-tier admin agent included)."""
    if (
        isinstance(policies, dict)
        and "no_subagents" in policies
        and not (ctx.agent_id == "ayman" and cm.is_owner(ctx))
    ):
        raise HubError(403, "only Ayman can change no_subagents")


# ------------------------------------------------------------------------------------ serialisers
def _gone_since(heard: str | None, now_: datetime) -> str | None:
    """The day a member was last heard, once that is two days ago."""
    if not heard:
        return None
    at = datetime.fromisoformat(heard.replace("Z", "+00:00"))
    return timefmt.on12(heard) if now_ - at > timedelta(days=2) else None


async def _members(
    db: Database, team_id: str, *, include_removed: bool = False
) -> list[dict[str, Any]]:
    rows = await db.fetchall(
        "SELECT m.*, (SELECT 1 FROM agents a WHERE a.id=m.agent_id AND a.revoked_at IS NULL) AS ready,"
        " s.state AS s_state, s.ctx_pct, s.working_on, s.last_active, s.reported_at, s.identity, s.blocked_since, s.blocked_waiting,"
        # TASK-188: what the member is on = the title of its newest in-progress pipeline task; `since` of the untracked-work warning
        " (SELECT t.title FROM tasks t WHERE t.team_id=m.team_id AND t.assignee_id=m.agent_id AND t.state='working'"
        "  ORDER BY t.updated_at DESC LIMIT 1) AS p_title,"
        " (SELECT u.since FROM pipeline_untracked u WHERE u.team_id=m.team_id AND u.agent_id=m.agent_id) AS untracked_since,"
        " (SELECT z.since FROM asleep z WHERE z.agent_id=m.agent_id) AS asleep_since,"
        f" EXISTS (SELECT 1 FROM agents a WHERE a.id=m.agent_id AND {cloud_members.WHO}) AS cloud,"
        " (SELECT x.status FROM teams x WHERE x.id=m.team_id) AS team_status,"
        " (SELECT p.heartbeat_at FROM presence p JOIN agents a ON a.id=p.agent_id AND a.kind='claude_code'"
        "  WHERE p.agent_id=m.agent_id AND p.connected=0) AS heard"
        " FROM team_members m LEFT JOIN team_member_state s ON s.team_id=m.team_id AND s.agent_id=m.agent_id"
        " WHERE m.team_id=?"
        + ("" if include_removed else " AND m.removed_at IS NULL")
        + " ORDER BY m.position, m.added_at, m.agent_id",
        (team_id,),
    )
    out = []
    ts = datetime.now(UTC)
    from hub.agents import (
        ctx as agent_ctx,
    )  # TASK-194: the freshest of {the agent's own report, the supervisor's number}

    own = await agent_ctx.self_reports(db, [r["agent_id"] for r in rows])
    for r in rows:
        status = r["s_state"]
        if status and r["reported_at"]:
            age = (
                ts - datetime.fromisoformat(r["reported_at"].replace("Z", "+00:00"))
            ).total_seconds()
            if age > cm.STALE_REPORT_S:
                status = "down"
        if r["asleep_since"]:
            status = "asleep"  # RM-6: its window is closed on purpose: not down, not offline
        cloud = (
            bool(r["cloud"]) and cloud_members.ON
        )  # no window on any host: the host's spec leaves it out
        if cloud:
            status = await cloud_members.status(db, r["agent_id"], ts, bool(r["p_title"]))
        # a cloud chat (it says its own state), asleep, or a team paused or stopped on purpose: silent, not gone
        meant = cloud or r["asleep_since"] or r["team_status"] != "running"
        gone = None if meant else _gone_since(r["heard"], ts)
        out.append({
            "team_id": r["team_id"], "agent_id": r["agent_id"], "role_title": r["role_title"], "role_key": r["role_key"],
            "parent_agent_id": r["parent_agent_id"], "model": r["model"], "effort": r["effort"], "position": r["position"],
            "tmux_target": r["tmux_target"], "session_id": r["session_id"], "added_at": r["added_at"], "removed_at": r["removed_at"],
            "agent_ready": bool(r["ready"]), "status": status, "managed": bool(r["managed"]),
            **({"cloud": True, "cloud_ok": bool(r["cloud_ok"])} if cloud else {}),
            "ctx": (cv := agent_ctx.choose(r["ctx_pct"] if status else None, r["reported_at"], own.get(r["agent_id"]), ts)),
            "ctx_pct": cv["pct"],
            # gone for days: said wherever members are listed, so nobody counts it as at work
            "working_on": f"gone since {gone}" if gone else r["p_title"] or (r["working_on"] if status else None),
            "gone_since": gone, "last_active": r["last_active"], "reported_at": r["reported_at"],
            "pipeline_task": r["p_title"], "untracked_since": r["untracked_since"],
            "identity_lost": bool(status and status != "down" and r["identity"] == "lost"),
            "blocked_waiting": r["blocked_waiting"] if status and status != "down" and r["blocked_since"] else None,
        })  # fmt: skip
    return out


def _tree(members: list[dict[str, Any]], root: str | None) -> dict[str, Any] | None:
    kids: dict[str | None, list[str]] = {}
    for m in members:
        kids.setdefault(m["parent_agent_id"], []).append(m["agent_id"])

    def build(a: str, seen: set[str]) -> dict[str, Any]:
        return {
            "agent_id": a,
            "children": [build(k, seen | {a}) for k in kids.get(a, []) if k not in seen],
        }

    return build(root, set()) if root else None


def team_json(r: Any, member_count: int) -> dict[str, Any]:
    return {
        "id": r["id"], "name": r["name"], "color": r["color"], "purpose": r["purpose"], "focus": r["focus"], "kind": r["kind"],
        "host": r["host"], "home_dir": r["home_dir"], "room_id": r["room_id"], "lead_agent_id": r["lead_agent_id"],
        "policies": cm.loads(r["policies"], {}), "status": r["status"], "created_by": r["created_by"],
        "created_at": r["created_at"], "updated_at": r["updated_at"], "member_count": member_count,
        "mode": r["mode"], "tmux_session": r["tmux_session"],
    }  # fmt: skip


async def _count(db: Database, team_id: str) -> int:
    r = await db.fetchone(
        "SELECT COUNT(*) n FROM team_members WHERE team_id=? AND removed_at IS NULL", (team_id,)
    )
    return r["n"]


async def list_teams(
    db: Database,
    ctx: AuthContext,
    *,
    host: str | None = None,
    status: str | None = None,
    mine: bool = False,
) -> list[dict[str, Any]]:
    q, args = "SELECT * FROM teams WHERE 1=1", []
    if cm.host_bound(ctx) and (own := await cm.own_machine(db, ctx)):
        host = own  # a host's supervisor lists its own machine's teams, whatever it asked for
    if host:
        q += " AND host=?"
        args.append(host)
    if status:
        sts = [s for s in status.split(",") if s]
        if any(s not in cm.TEAM_STATUSES for s in sts):
            raise HubError(422, "bad status")
        q += f" AND status IN ({','.join('?' * len(sts))})"
        args += sts
    else:
        q += " AND status != 'archived'"
    if mine or not cm.sees_all(ctx):
        q += " AND id IN (SELECT team_id FROM team_members WHERE agent_id=? AND removed_at IS NULL)"
        args.append(ctx.agent_id)
    rows = await db.fetchall(q + " ORDER BY name LIMIT 200", tuple(args))
    return [team_json(r, await _count(db, r["id"])) for r in rows]


async def get_team(db: Database, ctx: AuthContext, ref: str) -> dict[str, Any]:
    r = await cm.visible_team(db, ctx, ref)
    members = await _members(db, r["id"])
    return {
        **team_json(r, len(members)),
        "members": members,
        "hierarchy": _tree(members, r["lead_agent_id"]),
    }


# --------------------------------------------------------------------------------------- create
def _plan_members(
    slug: str, specs: Any, adopted: bool = False
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    errs: list[dict[str, str]] = []
    if not isinstance(specs, list) or not specs:
        return [], [_bad("members", "at least one member (the lead) is required")]
    if len(specs) > MAX_MEMBERS:
        return [], [_bad("members", f"at most {MAX_MEMBERS} members")]
    keys: dict[str, dict[str, Any]] = {}
    counts: dict[str, int] = {}
    plan: list[dict[str, Any]] = []
    for i, s in enumerate(specs):
        if not isinstance(s, dict):
            errs.append(_bad(f"members[{i}]", "must be an object"))
            continue
        key = str(s.get("key") or f"m{i}")
        if key in keys:
            errs.append(_bad(f"members[{i}].key", "duplicate key"))
            continue
        rk = s.get("role_key", "engineer")
        if rk not in cm.ROLE_KEYS:
            errs.append(_bad(f"members[{i}].role_key", f"one of {cm.ROLE_KEYS}"))
            continue
        title = str(s.get("role_title") or "").strip()
        model = str(s.get("model") or "").strip()
        if not (1 <= len(title) <= 80):
            errs.append(_bad(f"members[{i}].role_title", "1-80 characters"))
        if not (1 <= len(model) <= 80):
            errs.append(_bad(f"members[{i}].model", "required"))
        if s.get("effort") is not None and s["effort"] not in cm.EFFORTS:
            errs.append(_bad(f"members[{i}].effort", f"one of {cm.EFFORTS}"))
        counts[rk] = counts.get(rk, 0) + 1
        aid, window = f"{slug}-{rk}-{counts[rk]}", None
        if adopted:  # the members already run: the caller names their ids (existing hub agents or ids to create) and tmux windows
            aid, window = str(s.get("agent_id") or ""), str(s.get("window") or "")
            if not cm.AGENT_ID.match(aid):
                errs.append(
                    _bad(f"members[{i}].agent_id", "required for an adopted team (a-z 0-9 . _ -)")
                )
            if not re.fullmatch(r"[A-Za-z0-9_.-]{1,40}", window):
                errs.append(
                    _bad(f"members[{i}].window", "the existing tmux window name is required")
                )
        m = {"key": key, "agent_id": aid, "role_title": title, "role_key": rk, "model": model, "window": window,
             "effort": s.get("effort"), "parent_key": s.get("parent_key"), "position": i}  # fmt: skip
        keys[key] = m
        plan.append(m)
    roots = [m for m in plan if not m["parent_key"]]
    if len(roots) != 1:
        errs.append(_bad("members", f"exactly one root (the lead) is required, found {len(roots)}"))
    for m in plan:
        if m["parent_key"] and m["parent_key"] not in keys:
            errs.append(_bad("members", f"{m['key']}: unknown parent_key {m['parent_key']}"))
    if not errs:
        for m in plan:  # cycle check: walk up from every node
            seen, cur = set(), m
            while cur["parent_key"]:
                if cur["key"] in seen:
                    errs.append(_bad("members", "the hierarchy has a cycle"))
                    break
                seen.add(cur["key"])
                cur = keys[cur["parent_key"]]
            if errs:
                break
    return plan, errs


def _slugify(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    if not s or not s[0].isalpha():
        s = "t-" + s
    return s[:40].strip("-")


async def owner_agent(db: Database) -> str:
    r = await db.fetchone(
        "SELECT id FROM agents WHERE trust_tier='owner' AND revoked_at IS NULL ORDER BY id != 'ayman', created_at LIMIT 1"
    )
    return r["id"] if r else "ayman"


async def _in_a_team(db: Database, ids: list[str]) -> str | None:
    """The first of these agents that is in a team already."""
    row = await db.fetchone(
        "SELECT m.agent_id FROM team_members m JOIN teams t ON t.id=m.team_id AND t.status!='archived' WHERE m.removed_at IS NULL"
        f" AND m.agent_id IN ({','.join('?' * len(ids))})",  # noqa: S608 (placeholders only)
        tuple(ids),
    )
    return row["agent_id"] if row else None


async def create_team(
    db: Database, state: Any, ctx: AuthContext, spec: dict[str, Any], *, dry_run: bool = False
) -> dict[str, Any]:
    if not cm.sees_all(ctx):
        raise HubError(403, "creating a team needs the owner, admin or hub:teams")
    if cm.host_bound(ctx) and (spec.get("host") or "") != await cm.own_machine(db, ctx):
        raise HubError(403, "this supervisor serves another machine")
    owner_only_policies(ctx, spec.get("policies"))
    errs: list[dict[str, str]] = []
    name = str(spec.get("name") or "").strip()
    if not (1 <= len(name) <= 80):
        errs.append(_bad("name", "1-80 characters"))
    slug = spec.get("id") or _slugify(name)
    if not cm.SLUG.match(slug or ""):
        errs.append(_bad("id", "slug: a-z, 0-9, '-', 2-40 chars, starts with a letter"))
    color = spec.get("color") or "blue"
    if color not in cm.COLORS:
        errs.append(_bad("color", f"one of {cm.COLORS}"))
    kind = spec.get("kind") or "claude_code"
    if kind not in cm.KINDS:
        errs.append(_bad("kind", f"one of {cm.KINDS}"))
    host = spec.get("host") or ""
    if not cm.HOST.match(host):
        errs.append(_bad("host", "the id of a machine that reports to the hub"))
    elif why := await machines.no_team_there(db, host):
        errs.append(_bad("host", why))  # nobody there to run it
    home = spec.get("home_dir")
    if home is not None:
        try:
            cm.check_home_dir_value(home)
        except HubError as e:
            errs.append(_bad("home_dir", str(e.detail)))
    for f, lim in (("purpose", 2000), ("focus", 500)):
        if spec.get(f) is not None and len(str(spec[f])) > lim:
            errs.append(_bad(f, f"at most {lim} characters"))
    try:
        policies = normalize_policies(spec.get("policies"))
    except HubError as e:
        errs.append(_bad("policies", json.dumps(e.detail)))
        policies = dict(DEFAULT_POLICIES)
    mode = spec.get("mode") or "managed"
    if mode not in ("managed", "adopted"):
        errs.append(_bad("mode", "managed or adopted"))
    tsession = spec.get("tmux_session")
    if mode == "adopted" and not (
        isinstance(tsession, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,60}", tsession)
    ):
        errs.append(
            _bad("tmux_session", "the existing tmux session name is required for an adopted team")
        )
    if mode != "adopted":
        tsession = None
    plan, merrs = _plan_members(slug or "t", spec.get("members"), mode == "adopted")
    errs += merrs
    first = spec.get("first_job")
    if first is not None:
        try:
            if not isinstance(first, dict) or not all(
                isinstance(v, str | None) for v in first.values()
            ):
                raise HubError(
                    422, "an object with title, definition_of_done and maybe details, all text"
                )
            first = directives.check_text(
                first.get("title"), first.get("definition_of_done"), first.get("details")
            )
        except HubError as e:
            errs.append(_bad("first_job", str(e.detail)))
    if mode == "adopted" and not errs:
        ids = [m["agent_id"] for m in plan]
        if len(set(ids)) != len(ids):
            errs.append(_bad("members", "duplicate agent_id"))
        if other := await _in_a_team(db, ids):
            errs.append(_bad("members", f"{other} already belongs to another team"))
    clouds = {m["agent_id"] for m in plan if await cloud_members.is_cloud(db, m["agent_id"])}
    if clouds:
        cloud_members.need_owner(ctx)
        ups = {m["parent_key"] for m in plan}
        if any(m["agent_id"] in clouds and (not m["parent_key"] or m["key"] in ups) for m in plan):
            errs.append(_bad("members", cloud_members.NO_REPORTS))
    if not errs and await db.fetchone("SELECT 1 FROM teams WHERE id=?", (slug,)):
        raise HubError(409, {"code": "conflict", "message": f"team id {slug} is already taken"})
    if not errs and await db.fetchone(
        "SELECT 1 FROM teams WHERE lower(name)=lower(?) AND status!='archived'", (name,)
    ):
        raise HubError(409, {"code": "conflict", "message": "a team with this name exists"})
    if errs:
        raise HubError(422, {"code": "invalid", "message": "invalid team", "errors": errs})
    planned = {
        "id": slug,
        "members": [
            {
                k: m[k]
                for k in (
                    "key",
                    "agent_id",
                    "role_title",
                    "role_key",
                    "model",
                    "effort",
                    "parent_key",
                )
            }
            for m in plan
        ],
    }
    if dry_run:
        return {"ok": True, "planned": planned}
    by_key = {m["key"]: m["agent_id"] for m in plan}
    lead = next(m["agent_id"] for m in plan if not m["parent_key"])
    ts = now()
    owner = await owner_agent(db)
    room_id = new_id()
    try:
        async with db.write() as c:
            if mode == "adopted" and (other := await _in_a_team(db, [m["agent_id"] for m in plan])):
                raise HubError(
                    409, f"{other} already belongs to another team"
                )  # since a moment ago
            await c.execute(
                "INSERT INTO rooms(id, name, kind, topic, created_by, created_at) VALUES (?,?,?,?,?,?)",
                (room_id, f"team-{slug}", "group", f"Team room: {name}", owner, ts),
            )  # fmt: skip
            await c.execute(
                "INSERT INTO members(room_id, agent_id, role, joined_at) VALUES (?,?,'owner',?)",
                (room_id, owner, ts),
            )
            await c.execute(
                "INSERT INTO teams(id, name, color, purpose, focus, kind, host, home_dir, room_id, lead_agent_id, policies,"
                " status, created_by, created_at, updated_at, mode, tmux_session) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (slug, name, color, spec.get("purpose"), spec.get("focus"), kind, host, home, room_id, lead, json.dumps(policies), "provisioning", ctx.agent_id, ts, ts, mode, tsession),
            )  # fmt: skip
            for m in plan:
                await c.execute(
                    "INSERT INTO team_members(team_id, agent_id, role_title, role_key, parent_agent_id, model, effort, position, added_at, tmux_target, cloud_ok)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (slug, m["agent_id"], m["role_title"], m["role_key"], by_key.get(m["parent_key"]) if m["parent_key"] else None, m["model"], m["effort"], m["position"], ts, f"{tsession}:{m['window']}" if m.get("window") else None, int(m["agent_id"] in clouds)),
                )  # fmt: skip
            if first:  # before the run: the host reads it when it writes the lead's kickoff
                title, done, details = first
                await directives.write_new(
                    db, c, ctx, title, done, details, None, None, slug, [(None, slug)]
                )
            run = await provision.create_run(c, slug, "create", ctx.agent_id)
            await audit(c, ctx.agent_id, "team.create", slug, {"members": len(plan), "host": host})
    except sqlite3.IntegrityError as e:
        raise HubError(409, "team or room name already exists") from e
    await cm.emit(state, db, "team.updated", {"team_id": slug}, slug)
    await provision.announce_run(state, db, run, host)
    return {
        "team": await get_team(db, ctx, slug),
        "run": await provision.get_run_internal(db, run["id"]),
    }


# --------------------------------------------------------------------------------------- update
_EDITABLE = (
    "name",
    "color",
    "purpose",
    "focus",
    "policies",
    "home_dir",
    "host",
    "lead_agent_id",
    "status",
    "room_id",
)


async def update_team(
    db: Database, state: Any, ctx: AuthContext, ref: str, **fields: Any
) -> dict[str, Any]:
    team = await cm.visible_team(db, ctx, ref)
    await cm.need_manage(db, ctx, team)
    bad = set(fields) - set(_EDITABLE)
    if bad:
        raise HubError(422, f"cannot change: {sorted(bad)}")
    if not fields:
        raise HubError(422, "nothing to change")
    owner_only_policies(ctx, fields.get("policies"))
    sets: dict[str, Any] = {}
    moves = False  # to another Claude account
    for k, v in fields.items():
        if k == "name":
            if not isinstance(v, str) or not (1 <= len(v.strip()) <= 80):
                raise HubError(422, "name must be 1-80 characters")
            v = v.strip()
        elif k == "color" and v not in cm.COLORS:
            raise HubError(422, f"color one of {cm.COLORS}")
        elif k == "host":
            if not cm.HOST.match(str(v)):
                raise HubError(422, "bad host")
            if v != team["host"] and (why := await machines.no_team_there(db, v)):
                raise HubError(422, why)
        elif k == "home_dir" and v is not None:
            cm.check_home_dir_value(v)
        elif k == "status":
            if v not in cm.TEAM_STATUSES:
                raise HubError(422, "bad status")
            if not (cm.is_owner(ctx) or cm.is_admin(ctx)):
                raise HubError(
                    403,
                    "only the owner or an admin sets status directly; use start/stop/pause/resume",
                )
        elif k == "policies":
            had = cm.loads(team["policies"], dict(DEFAULT_POLICIES))
            v = normalize_policies(v, had)
            moves = v.get("claude_account", "main") != had.get("claude_account", "main")
            if moves and team["status"] not in ("stopped", "failed"):
                raise HubError(409, "stop the team first: its Claude account changes at a start")
            v = json.dumps(v)
        elif k == "lead_agent_id":
            if not await cm.member_of(db, team["id"], str(v)):
                raise HubError(422, "the lead must be an active member")
            if await cloud_members.is_cloud(db, str(v)):
                raise HubError(422, f"{cloud_members.NO_REPORTS}: it cannot be the lead")
        elif k == "room_id":
            if not await db.fetchone("SELECT 1 FROM rooms WHERE id=?", (v,)):
                raise HubError(422, "room not found")
        elif (
            k in ("purpose", "focus", "home_dir")
            and v is not None
            and len(str(v)) > (2000 if k == "purpose" else 500)
        ):
            raise HubError(422, f"{k} too long")
        sets[k] = v
    ts = now()
    needs_run = any(k in sets for k in ("policies", "home_dir", "host"))
    run = None
    try:
        async with rule_locks.guarded_write(db, ctx, team["id"], "a team update") as c:
            if moves and (waiting := await provision.open_run(c, team["id"])) is not None:
                raise RunPending(  # a Start under way would come up on the account it had
                    409,
                    f"this team's {waiting['action']} is still in progress: wait for it to finish",
                )
            cols = ", ".join(f"{k}=?" for k in sets)  # column names come from _EDITABLE
            await c.execute(
                f"UPDATE teams SET {cols}, updated_at=? WHERE id=?",
                (*sets.values(), ts, team["id"]),
            )
            if "name" in sets:
                # the team's room says whose it is in its topic; its name is the address agents write to and stays. A topic
                # somebody changed by hand is left alone
                await c.execute(
                    "UPDATE rooms SET topic=? WHERE id=? AND topic=?",
                    (f"Team room: {sets['name']}", team["room_id"], f"Team room: {team['name']}"),
                )
            if "lead_agent_id" in sets:  # the lead is the single root
                await c.execute(
                    "UPDATE team_members SET parent_agent_id=NULL, role_key='lead' WHERE team_id=? AND agent_id=?",
                    (team["id"], sets["lead_agent_id"]),
                )
                await c.execute(
                    "UPDATE team_members SET parent_agent_id=?, role_key=CASE WHEN role_key='lead' THEN 'manager' ELSE role_key END WHERE team_id=? AND agent_id=? AND removed_at IS NULL",
                    (sets["lead_agent_id"], team["id"], team["lead_agent_id"]),
                )
                for who in (sets["lead_agent_id"], team["lead_agent_id"]):
                    async with c.execute(
                        "SELECT role_key FROM team_members WHERE team_id=? AND agent_id=? AND removed_at IS NULL",
                        (team["id"], who),
                    ) as cur:
                        held = await cur.fetchone()
                    if held:
                        await identities.rescope(c, ctx.agent_id, who, held["role_key"])
            if needs_run:
                run = await provision.create_run(c, team["id"], "edit", ctx.agent_id)
            await audit(c, ctx.agent_id, "team.update", team["id"], {"fields": sorted(sets)})
    except sqlite3.IntegrityError as e:
        raise HubError(409, "a team with this name exists") from e
    if "no_subagents" in (fields.get("policies") or {}):
        # RULES.md: the Teams page switch is the Default ruleset's team rule; turning it off removes that rule
        on = json.loads(sets["policies"])["no_subagents"] is True
        await rules.sync_team_policy(
            db, ctx.agent_id, team["id"], on, getattr(state, "notifier", None)
        )
    await cm.emit(state, db, "team.updated", {"team_id": team["id"]}, team["id"])
    if run:
        await provision.announce_run(state, db, run, sets.get("host", team["host"]))
    return await get_team(db, ctx, team["id"])


async def delete_team(
    db: Database,
    state: Any,
    ctx: AuthContext,
    ref: str,
    *,
    delete_files: bool = False,
    confirm: bool = False,
) -> dict[str, Any] | None:
    """Archive a team. A team the host never provisioned is archived at once (returns None). A provisioned one gets a run
    `archive` (or `delete`, which also removes the home directory when `confirm`): the host stops it, revokes its agents,
    wipes its Keychain items and keeps the charter, and `finish_run(succeeded)` completes the archive (members and room)."""
    team = await cm.visible_team(db, ctx, ref)
    if not cm.sees_all(ctx):
        raise HubError(403, "only the owner, an admin or hub:teams can archive a team")
    if team["status"] == "archived":
        raise HubError(409, "team is already archived")
    if delete_files and not confirm:
        raise HubError(422, "delete_files needs confirm=1 (it removes the team's home directory)")
    await rule_locks.check_leaving(db, ctx, team["id"])  # a host run archives later: refuse it now
    ts = now()
    run = None
    async with rule_locks.guarded_write(db, ctx, team["id"], "archiving the team") as c:
        if await _host_has_work(c, team["id"], team["mode"]):
            waiting = await provision.open_run(c, team["id"])
            if waiting is not None and waiting["action"] in ("archive", "delete"):
                raise RunPending(409, "an archive run is already waiting for the host")
            if waiting is not None:
                raise RunPending(
                    409,
                    f"this team's {waiting['action']} is still in progress: wait for it to finish",
                )
            run = await provision.create_run(
                c,
                team["id"],
                "delete" if delete_files else "archive",
                ctx.agent_id,
                {"confirm_delete": bool(delete_files and confirm)},
            )
        else:
            await provision.archive_now(c, team["id"], ts)
        await audit(
            c,
            ctx.agent_id,
            "team.archive",
            team["id"],
            {"run": run["id"] if run else None, "delete_files": delete_files},
        )
    await cm.emit(state, db, "team.updated", {"team_id": team["id"]}, team["id"])
    if run:
        await provision.announce_run(state, db, run, team["host"])
        return {
            "team": await get_team(db, ctx, team["id"]),
            "run": await provision.get_run_internal(db, run["id"]),
        }
    return None


async def lead_lifecycle(
    db: Database, state: Any, ctx: AuthContext, ref: str, action: str, reason: str | None = None
) -> dict[str, Any]:
    """TASK-196: pause/resume by the team LEAD (the owner told the team in chat), for ITS OWN team only. Anyone else (a member, a lead of
    another team, an agent outside the team) gets 403, even for a team they cannot see; the owner/admin keep their console power.
    Queues the very same supervisor run as the console button (PAUSE file + status + pause gate). Already in the wanted state: a no-op
    (a lead repeating itself is not an error). Audited with the tool as the source and the lead's reason."""
    if action not in ("pause", "resume"):
        raise HubError(422, "action is pause or resume")
    team = await cm.team_row(db, ref) or await db.fetchone(
        "SELECT * FROM teams WHERE lower(name)=lower(?) AND status!='archived'", (ref,)
    )
    if team is None or not (await cm.sees_team(db, ctx, team) or await cm.is_lead(db, ctx, team)):
        raise HubError(403, "only the lead of this team (or the owner) can pause or resume it")
    if team["status"] == "archived":
        raise HubError(409, "team is archived")
    wanted = "paused" if action == "pause" else "running"
    if team["status"] not in ("running", "paused"):
        raise HubError(409, f"cannot {action} a team that is {team['status']}")
    if team["status"] == wanted:
        return {"team": await get_team(db, ctx, team["id"]), "run": None, "noop": True}
    if team["mode"] == "adopted":
        # An adopted team is supervised by its own scripts (the host only observes it): there is no PAUSE file or run to queue. The hub
        # records the pause (status + note), so the card says Paused and the team's own scripts/lead honour it. Audited like the tool path.
        async with db.write() as c:
            await c.execute(
                "UPDATE teams SET status=?, updated_at=? WHERE id=?", (wanted, now(), team["id"])
            )
            note = (
                {"reason": (reason or "paused by the team lead")[:120], "resume_at": None}
                if action == "pause"
                else None
            )
            await team_status.store_pause(c, team["id"], note, ctx.agent_id)
            await audit(
                c,
                ctx.agent_id,
                f"team.{action}",
                team["id"],
                {"via": "lead_tool", "adopted": True, "reason": (reason or "")[:300]},
            )
        await cm.emit(state, db, "team.updated", {"team_id": team["id"]}, team["id"])
        return {"team": await get_team(db, ctx, team["id"]), "run": None, "noop": False}
    out = await lifecycle(db, state, ctx, team["id"], action, via="lead_tool", reason=reason)
    out["noop"] = False
    return out


class RunPending(HubError):
    """Another run of this team (start/stop/pause/resume/archive/delete) has not finished."""


async def lifecycle(
    db: Database,
    state: Any,
    ctx: AuthContext,
    ref: str,
    action: str,
    via: str | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    team = await cm.visible_team(db, ctx, ref)
    await cm.need_manage(db, ctx, team)
    if team["status"] == "archived":
        raise HubError(409, "team is archived")
    if team["mode"] == "adopted":
        raise HubError(
            409,
            "an adopted team is not started, stopped, paused or resumed from the hub: it already runs and the host only observes it",
        )
    host = await machines.host_state(db, team["host"])
    if (
        host["known"]
        and not host["up"]
        and (action != "stop" or team["status"] in ("running", "paused"))
    ):
        # nobody on that machine can open or close terminals now; a queued run would act hours later, unseen
        raise HubError(409, f"{host['label']} is asleep: {action} when it is open")
    ts = now()
    run = None
    async with db.write() as c:
        waiting = await provision.open_run(c, team["id"])
        if waiting is not None and waiting["action"] != action:
            raise RunPending(
                409,
                f"this team's {waiting['action']} is still in progress: wait for it to finish, then {action}",
            )
        # as it is now: the run that this one waited for may have just ended
        status = (await cm.team_row(db, team["id"]) or team)["status"]
        if waiting is None and status not in LIFECYCLE[action]:
            raise HubError(409, f"cannot {action} a team that is {status}")
        if waiting is not None:
            pass  # a second click or retry: the same run, never another
        elif action == "stop" and not await _ever_provisioned(c, team["id"]):
            # called off before any host set it up: the waiting create must not provision it afterwards
            await provision.cancel_unclaimed(
                c, ("create",), "the team was stopped", team_id=team["id"]
            )
            await c.execute(
                "UPDATE teams SET status='stopped', updated_at=? WHERE id=?", (ts, team["id"])
            )
        else:
            run = await provision.create_run(c, team["id"], action, ctx.agent_id)
        detail = {"via": via, "reason": (reason or "")[:300]} if via else None
        if waiting is None:
            await audit(c, ctx.agent_id, f"team.{action}", team["id"], detail)
    if waiting is not None:
        return {
            "team": await get_team(db, ctx, team["id"]),
            "run": await provision.get_run_internal(db, waiting["id"]),
        }
    await cm.emit(state, db, "team.updated", {"team_id": team["id"]}, team["id"])
    if run:
        await provision.announce_run(state, db, run, team["host"])
    return {
        "team": await get_team(db, ctx, team["id"]),
        "run": await provision.get_run_internal(db, run["id"]) if run else None,
    }


MEMBER_ACTIONS = ("stop", "resume")


async def stopped_members(db: Database, team_id: str) -> set[str]:
    """TEAMS-MEMBER-STOP: the members whose LAST finished stop/resume run was a stop (a team Stop or Start clears them all). Derived
    from the run history: nothing else stores it. An edit run that brought an agent in says how it arrived, and counts from the
    moment it was asked for: a stop Ayman gave before a move is not lost while the host is still at it."""
    rows = await db.fetchall(
        "SELECT p.action, p.detail FROM provision_runs p WHERE p.team_id=? AND p.step='_run' AND p.state='requested'"
        " AND (p.action='edit' OR (p.action IN ('create','start','stop','member_stop','member_resume') AND EXISTS (SELECT 1"
        " FROM provision_runs q WHERE q.run_id=p.run_id AND q.step='_run' AND q.state='succeeded'))) ORDER BY p.at, p.rowid",
        (team_id,),
    )
    out: set[str] = set()
    for r in rows:
        if r["action"] in ("create", "start", "stop"):
            out.clear()  # the whole team went down (nothing is "stopped by hand" then) or a start brought every member back
            continue
        try:
            opts = json.loads(r["detail"] or "{}").get("options") or {}
        except ValueError:
            continue
        if r["action"] == "edit":
            who, held = str(opts.get("arrived") or ""), opts.get("stopped") is True
        else:
            who, held = str(opts.get("member") or ""), r["action"] == "member_stop"
        if who:
            (out.add if held else out.discard)(who)
    return out


async def member_lifecycle(
    db: Database, state: Any, ctx: AuthContext, ref: str, agent_id: str, action: str
) -> dict[str, Any]:
    """TEAMS-MEMBER-STOP: stop or resume ONE member (its window and processes) without touching the rest of the team. The team must be
    running or paused; the same run queue as the team buttons, so a second click is the same run. The team's status never changes."""
    if action not in MEMBER_ACTIONS:
        raise HubError(422, "action is stop or resume")
    team = await cm.visible_team(db, ctx, ref)
    await cm.need_manage(db, ctx, team)
    if team["mode"] == "adopted":
        raise HubError(409, "an adopted team's members are not stopped from the hub")
    if team["status"] not in ("running", "paused"):
        raise HubError(409, f"cannot {action} a member of a team that is {team['status']}")
    member = next((m for m in await _active(db, team["id"]) if m["agent_id"] == agent_id), None)
    if member is None:
        raise HubError(404, "no such member in this team")
    host = await machines.host_state(db, team["host"])
    if (
        host["known"] and not host["up"]
    ):  # as lifecycle(): a queued run would act hours later, unseen
        raise HubError(409, f"{host['label']} is asleep: {action} when it is open")
    kind = f"member_{action}"
    async with db.write() as c:
        waiting = await provision.open_run(c, team["id"])
        if waiting is not None:
            raise RunPending(
                409,
                f"this team's {waiting['action']} is still in progress: wait for it to finish",
            )
        run = await provision.create_run(c, team["id"], kind, ctx.agent_id, {"member": agent_id})
        await audit(c, ctx.agent_id, f"team.{kind}", team["id"], {"member": agent_id})
    await provision.announce_run(state, db, run, team["host"])
    return {"run": await provision.get_run_internal(db, run["id"])}


def sleep_command_teams(settings: Any) -> set[str]:
    return {t.strip() for t in settings.sleep_command_teams.split(",") if t.strip()}


async def member_sleep(
    db: Database, state: Any, ctx: AuthContext, ref: str, agent_id: str
) -> dict[str, Any]:
    """RM-6 step 3a: put ONE member to sleep by command, never by itself. Only Ayman or that team's own lead, and off unless
    HUB_SLEEP_COMMAND_TEAMS names the team. Refused here for what the hub can say; its host asks again, and looks for itself,
    right before it closes the member."""
    from hub.teams import sleep  # late: that module reaches this one through the delivery code

    team = await cm.visible_team(db, ctx, ref)
    if not (cm.is_owner(ctx) or await cm.is_lead(db, ctx, team)):
        raise HubError(403, "only Ayman or this team's own lead can put a member to sleep")
    if team["id"] not in sleep_command_teams(state.settings):
        raise HubError(409, f"putting a member to sleep is not switched on for team {team['id']} (HUB_SLEEP_COMMAND_TEAMS)")  # fmt: skip
    if team["mode"] == "adopted":
        raise HubError(409, "an adopted team's members are not put to sleep")
    if team["status"] != "running":
        raise HubError(409, f"not put to sleep: the team is {team['status']}")
    if not any(m["agent_id"] == agent_id for m in await _active(db, team["id"])):
        raise HubError(404, "no such member in this team")
    host = await machines.host_state(db, team["host"])
    if host["known"] and not host["up"]:
        raise HubError(409, f"{host['label']} is asleep: nothing can be closed there now")
    if await sleep.asleep(db, agent_id):
        raise HubError(409, "it is asleep already")
    if why := await sleep.hub_reasons(db, agent_id, datetime.now(UTC)):
        raise HubError(409, "not put to sleep: " + "; ".join(why))
    async with db.write() as c:
        waiting = await provision.open_run(c, team["id"])
        if waiting is not None:
            raise RunPending(
                409,
                f"this team's {waiting['action']} is still in progress: wait for it to finish",
            )
        run = await provision.create_run(
            c, team["id"], "member_sleep", ctx.agent_id, {"member": agent_id}
        )
        await audit(c, ctx.agent_id, "team.member_sleep", team["id"], {"member": agent_id})
    await provision.announce_run(state, db, run, team["host"])
    return {"run": await provision.get_run_internal(db, run["id"])}


async def member_restart(
    db: Database, state: Any, ctx: AuthContext, ref: str, agent_id: str
) -> dict[str, Any]:
    """MEMBER-RESTART: start ONE member again, in the same session, so that new launch settings reach it. Only Ayman or that
    team's own lead, never the lead itself. Its host does it at the first moment nothing is lost by it."""
    from hub.teams import sleep  # late: that module reaches this one through the delivery code

    team = await cm.visible_team(db, ctx, ref)
    if not (cm.is_owner(ctx) or await cm.is_lead(db, ctx, team)):
        raise HubError(403, "only Ayman or this team's own lead can restart a member")
    if await cloud_members.is_member(db, agent_id, team["id"]):
        if team["status"] != "running":
            raise HubError(409, f"not restarted: the team is {team['status']}")
        return await cloud_members.restart(db, state, ctx, team, agent_id)
    if team["mode"] == "adopted":
        raise HubError(409, "an adopted team's members are not restarted from the hub")
    if team["status"] != "running":
        raise HubError(409, f"not restarted: the team is {team['status']}")
    member = next((m for m in await _active(db, team["id"]) if m["agent_id"] == agent_id), None)
    if member is None:
        raise HubError(404, "no such member in this team")
    if agent_id == team["lead_agent_id"]:
        raise HubError(409, "the lead is not restarted this way")
    host = await machines.host_state(db, team["host"])
    if host["known"] and not host["up"]:
        raise HubError(409, f"{host['label']} is asleep: restart when it is open")
    if agent_id in await stopped_members(db, team["id"]):
        raise HubError(409, "it is stopped: resume it instead")
    if await sleep.asleep(db, agent_id):
        raise HubError(409, "it is asleep: it starts with new settings when it wakes")
    async with db.write() as c:
        waiting = await provision.open_run(c, team["id"])
        if waiting is not None:
            raise RunPending(
                409,
                f"this team's {waiting['action']} is still in progress: wait for it to finish",
            )
        run = await provision.create_run(
            c, team["id"], "member_restart", ctx.agent_id, {"member": agent_id}
        )
        await audit(c, ctx.agent_id, "team.member_restart", team["id"], {"member": agent_id})
    await provision.announce_run(state, db, run, team["host"])
    return {"run": await provision.get_run_internal(db, run["id"])}


async def host_removal(db: Database, team_id: str, mode: str) -> bool:
    """Would archiving this team be carried out by its host (stop, revoke, Keychain), rather than by the hub's records alone?"""
    if mode == "adopted":  # only the members it was given from the console
        return await db.fetchone(_HOSTED_SQL, (team_id,)) is not None
    return await db.fetchone(_PROVISIONED_SQL, (team_id,)) is not None


_HOSTED_SQL = "SELECT 1 FROM team_members WHERE team_id=? AND managed=1 AND removed_at IS NULL"
_EVER_HOSTED_SQL = "SELECT 1 FROM team_members WHERE team_id=? AND managed=1"


async def _host_has_work(c: Any, team_id: str, mode: str) -> bool:
    """Is there anything on the host to stop, revoke or wipe when this team goes?"""
    if mode != "adopted":
        return await _ever_provisioned(c, team_id)
    async with c.execute(_HOSTED_SQL, (team_id,)) as cur:
        if await cur.fetchone() is not None:
            return True
    # one was removed and the host has not done that yet: its session and identity are still there
    async with c.execute(_EVER_HOSTED_SQL, (team_id,)) as cur:
        return await cur.fetchone() is not None and await provision.open_run(c, team_id) is not None


_PROVISIONED_SQL = (
    "SELECT 1 FROM provision_runs WHERE team_id=? AND step='_run' AND state='succeeded' LIMIT 1"
)


async def _ever_provisioned(c: Any, team_id: str) -> bool:
    async with c.execute(_PROVISIONED_SQL, (team_id,)) as cur:
        return await cur.fetchone() is not None


# --------------------------------------------------------------------------------------- members
async def _say(db: Database, state: Any, team: Any, text: str, mention: str | None = None) -> None:
    """One system line in the team room about a change of its members."""
    from hub.teams.pipeline import _room_system  # lazy: the pipeline reads this module

    if team["room_id"]:
        await _room_system(db, state, team["room_id"], " ".join(text.split()), mention)


def _called(rows: list[Any], agent_id: str | None) -> str:
    return next((str(r["role_title"]) for r in rows if r["agent_id"] == agent_id), str(agent_id))


async def _active(db: Database, team_id: str) -> list[Any]:
    return await db.fetchall(
        "SELECT * FROM team_members WHERE team_id=? AND removed_at IS NULL", (team_id,)
    )


def _would_cycle(rows: list[Any], agent_id: str, new_parent: str | None) -> bool:
    parent = {r["agent_id"]: r["parent_agent_id"] for r in rows}
    parent[agent_id] = new_parent
    cur, seen = new_parent, {agent_id}
    while cur:
        if cur in seen:
            return True
        seen.add(cur)
        cur = parent.get(cur)
    return False


async def add_member(
    db: Database, state: Any, ctx: AuthContext, ref: str, spec: dict[str, Any]
) -> dict[str, Any]:
    team = await cm.visible_team(db, ctx, ref)
    await cm.need_manage(db, ctx, team)
    rows = await _active(db, team["id"])
    if len(rows) >= HOST_MAX_MEMBERS:
        raise HubError(422, f"A team has at most {HOST_MAX_MEMBERS} agents.")
    rk = spec.get("role_key", "engineer")
    if rk not in cm.ROLE_KEYS or rk == "lead":
        raise HubError(
            422,
            "role_key must be one of manager|engineer|reviewer|researcher|custom (the lead is set on the team)",
        )
    title, model = str(spec.get("role_title") or "").strip(), str(spec.get("model") or "").strip()
    if not (1 <= len(title) <= 80) or not (1 <= len(model) <= 80):
        raise HubError(422, "role_title and model are required")
    if spec.get("effort") is not None and spec["effort"] not in cm.EFFORTS:
        raise HubError(422, f"effort one of {cm.EFFORTS}")
    parent = spec.get("parent_agent_id")
    if parent is None or parent not in {r["agent_id"] for r in rows}:
        raise HubError(422, "parent_agent_id must be an active member of this team")
    agent_id = spec.get("agent_id")
    in_cloud = bool(agent_id) and await cloud_members.is_cloud(db, str(agent_id))
    if in_cloud:
        cloud_members.need_owner(ctx)
    if await cloud_members.is_cloud(db, parent):
        raise HubError(422, f"{cloud_members.NO_REPORTS}: pick another parent_agent_id")
    # on an adopted team a member the hub makes up is the host's to start and stop; a named one already runs by itself
    managed = int(team["mode"] == "adopted" and agent_id is None)
    if managed and not cm.is_owner(
        ctx
    ):  # it creates an identity and starts a session: the owner's call alone
        raise HubError(
            403,
            "This team runs on its own: only the owner can add an agent the host starts. Name an agent that already runs.",
        )

    async def free_id() -> str:
        if agent_id is None:
            n = 1 + sum(
                1
                for r in await db.fetchall(
                    "SELECT agent_id FROM team_members WHERE team_id=? AND role_key=?",
                    (team["id"], rk),
                )
            )
            made = f"{team['id']}-{rk}-{n}"
            while await db.fetchone(
                "SELECT 1 FROM team_members WHERE team_id=? AND agent_id=?", (team["id"], made)
            ):
                n += 1
                made = f"{team['id']}-{rk}-{n}"
            return made
        if not cm.AGENT_ID.match(agent_id):
            raise HubError(422, "bad agent_id")
        if not in_cloud and not agent_id.startswith(team["id"] + "-"):
            raise HubError(
                422,
                f"agent_id must start with the team slug ({team['id']}-): the provisioner can only create such ids",
            )
        taken = await db.fetchone(
            "SELECT 1 FROM team_members WHERE team_id=? AND agent_id=? AND removed_at IS NULL",
            (team["id"], agent_id),
        )
        if taken:
            raise HubError(409, "already a member")
        return agent_id

    ts = now()
    async with rule_locks.guarded_write(db, ctx, team["id"], "adding a member") as c:
        # its place and its id are taken where it is written: two added at the same moment are two members, within the limit
        if len(await _active(db, team["id"])) >= HOST_MAX_MEMBERS:
            raise HubError(422, f"A team has at most {HOST_MAX_MEMBERS} agents.")
        agent_id = await free_id()
        await c.execute(
            "INSERT INTO team_members(team_id, agent_id, role_title, role_key, parent_agent_id, model, effort, position, added_at,"
            " managed, cloud_ok) VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(team_id, agent_id) DO UPDATE SET role_title=excluded.role_title,"
            " role_key=excluded.role_key, parent_agent_id=excluded.parent_agent_id, model=excluded.model, effort=excluded.effort,"
            " removed_at=NULL, added_at=excluded.added_at, managed=excluded.managed, cloud_ok=excluded.cloud_ok",
            (team["id"], agent_id, title, rk, parent, model, spec.get("effort"), int(spec.get("position", len(rows))), ts, managed, int(in_cloud)),
        )  # fmt: skip
        run = None
        if in_cloud:  # nothing for the host to do
            await cloud_members.join_room(c, team["room_id"], agent_id)
        else:
            run = await provision.create_run(c, team["id"], "edit", ctx.agent_id)
        await audit(c, ctx.agent_id, "team.member.add", team["id"], {"agent": agent_id})
    await cm.emit(state, db, "team.updated", {"team_id": team["id"]}, team["id"])
    if run:
        await provision.announce_run(state, db, run, team["host"])
    by = "" if cm.is_owner(ctx) else f", added by {_called(rows, ctx.agent_id)}"
    await _say(db, state, team, f"{title} joined under {_called(rows, parent)}{by}.")
    return next(m for m in await _members(db, team["id"]) if m["agent_id"] == agent_id)


async def update_member(
    db: Database, state: Any, ctx: AuthContext, ref: str, agent_id: str, **f: Any
) -> dict[str, Any]:
    team = await cm.visible_team(db, ctx, ref)
    host_fields = {"tmux_target", "session_id"}
    if set(f) <= host_fields:
        if not cm.sees_all(ctx):
            raise HubError(403, "only a director/host identity writes tmux_target/session_id")
    else:
        await cm.need_manage(db, ctx, team)
    allowed = {
        "role_title",
        "role_key",
        "parent_agent_id",
        "model",
        "effort",
        "position",
    } | host_fields
    if set(f) - allowed or not f:
        raise HubError(422, f"changeable: {sorted(allowed)}")
    rows = await _active(db, team["id"])
    me = next((r for r in rows if r["agent_id"] == agent_id), None)
    if me is None:
        raise HubError(404, "member not found")
    if "role_key" in f and (
        f["role_key"] not in cm.ROLE_KEYS
        or (f["role_key"] == "lead") != (agent_id == team["lead_agent_id"])
    ):
        raise HubError(
            422, "bad role_key (the lead keeps role_key lead; change lead_agent_id on the team)"
        )
    if "effort" in f and f["effort"] is not None and f["effort"] not in cm.EFFORTS:
        raise HubError(422, f"effort one of {cm.EFFORTS}")
    for k in ("role_title", "model"):
        if k in f and not (1 <= len(str(f[k]).strip()) <= 80):
            raise HubError(422, f"{k} is required")
    if "parent_agent_id" in f:
        if agent_id == team["lead_agent_id"]:
            raise HubError(409, "the lead cannot be re-parented")
        np = f["parent_agent_id"]
        if np not in {r["agent_id"] for r in rows}:
            raise HubError(422, "parent must be an active member")
        if await cloud_members.is_cloud(db, np):
            raise HubError(422, f"{cloud_members.NO_REPORTS}: pick another parent")
        if _would_cycle(rows, agent_id, np):
            raise HubError(409, "that would create a cycle in the hierarchy")
    cols = ", ".join(f"{k}=?" for k in f)  # keys validated against `allowed`
    async with rule_locks.guarded_write(db, ctx, team["id"], "a member change") as c:
        if "parent_agent_id" in f and _would_cycle(
            await _active(db, team["id"]), agent_id, f["parent_agent_id"]
        ):  # two moves at the same moment
            raise HubError(409, "that would create a cycle in the hierarchy")
        await c.execute(
            f"UPDATE team_members SET {cols} WHERE team_id=? AND agent_id=?",
            (*f.values(), team["id"], agent_id),
        )
        if "role_title" in f and f["role_title"] != me["role_title"]:
            await _rename_agent(c, agent_id, team["name"], me["role_title"], str(f["role_title"]))
        if "role_key" in f and f["role_key"] != me["role_key"]:
            await identities.rescope(c, ctx.agent_id, agent_id, f["role_key"])
        run = None
        if set(f) - host_fields:
            run = await provision.create_run(c, team["id"], "edit", ctx.agent_id)
        await audit(
            c,
            ctx.agent_id,
            "team.member.update",
            team["id"],
            {"agent": agent_id, "fields": sorted(f)},
        )
    await cm.emit(state, db, "team.updated", {"team_id": team["id"]}, team["id"])
    if run:
        await provision.announce_run(state, db, run, team["host"])
    if "parent_agent_id" in f and f["parent_agent_id"] != me["parent_agent_id"]:
        await _say(
            db,
            state,
            team,
            f"{f.get('role_title', me['role_title'])} now reports to {_called(rows, f['parent_agent_id'])}.",
        )
    return next(m for m in await _members(db, team["id"]) if m["agent_id"] == agent_id)


async def _rename_agent(c: Any, agent_id: str, team_name: str, old: str, new: str) -> None:
    """The hub identity follows a renamed member, only where its shown name is the provisioner's own "<title> (<team>)" and the
    new one does not read like another agent."""
    shown = f"{new.strip()} ({team_name})"
    if await agents.name_clash(c, agent_id, shown) is None:
        await c.execute(
            "UPDATE agents SET display_name=? WHERE id=? AND display_name=?",
            (shown, agent_id, f"{old} ({team_name})"),
        )


async def remove_member(
    db: Database, state: Any, ctx: AuthContext, ref: str, agent_id: str
) -> None:
    team = await cm.visible_team(db, ctx, ref)
    await cm.need_manage(db, ctx, team)
    me = await cm.member_of(db, team["id"], agent_id)
    if me is None:
        raise HubError(404, "member not found")
    if agent_id == team["lead_agent_id"]:
        raise HubError(409, "the lead cannot be removed; change lead_agent_id first")
    ts = now()
    rows = await _active(db, team["id"])
    async with rule_locks.guarded_write(db, ctx, team["id"], f"removing {agent_id}") as c:
        await dtasks.release(c, agent_id, ts, team["id"])
        await c.execute(
            "UPDATE team_members SET parent_agent_id=? WHERE team_id=? AND parent_agent_id=? AND removed_at IS NULL",
            (me["parent_agent_id"], team["id"], agent_id),
        )
        await c.execute(
            "UPDATE team_members SET removed_at=? WHERE team_id=? AND agent_id=?",
            (ts, team["id"], agent_id),
        )
        await c.execute(
            "DELETE FROM team_member_state WHERE team_id=? AND agent_id=?", (team["id"], agent_id)
        )
        if team["room_id"]:
            await c.execute(
                "DELETE FROM members WHERE room_id=? AND agent_id=? AND role!='owner'",
                (team["room_id"], agent_id),
            )
        run = await provision.create_run(c, team["id"], "edit", ctx.agent_id)
        await audit(c, ctx.agent_id, "team.member.remove", team["id"], {"agent": agent_id})
    await cm.emit(state, db, "team.updated", {"team_id": team["id"]}, team["id"])
    await provision.announce_run(state, db, run, team["host"])
    under = _called(rows, me["parent_agent_id"])
    had = any(r["parent_agent_id"] == agent_id for r in rows)
    moved = f"; its reports moved under {under}" if had else ""
    text, lead = f"{_called(rows, agent_id)} was removed{moved}.", None
    if team["mode"] == "adopted" and not me["managed"]:
        lead = team["lead_agent_id"]
        text += f" Its session keeps running: {lead}, stop it."
    await _say(db, state, team, text, lead)


async def added_by_others(db: Database, since: str) -> list[dict[str, Any]]:
    """Item 31: members somebody other than Ayman added and who are still there, newest first: Activity shows them with Remove."""
    rows = await db.fetchall(
        "SELECT a.at, a.agent_id AS by_id, t.id AS team_id, t.name AS team, m.agent_id, m.role_title FROM audit_log a"
        " JOIN teams t ON t.id=a.target AND t.status!='archived' JOIN team_members m ON m.team_id=t.id"
        " AND m.agent_id=json_extract(a.detail, '$.agent') AND m.removed_at IS NULL"
        " WHERE a.action='team.member.add' AND a.at>? AND NOT EXISTS (SELECT 1 FROM agents o WHERE o.id=a.agent_id"
        " AND o.trust_tier='owner') ORDER BY a.at DESC LIMIT 20",
        (since,),
    )
    return [dict(r) for r in rows]


async def room_sync(db: Database, state: Any, ctx: AuthContext, ref: str) -> dict[str, Any]:
    """Join every READY active member to the team room (lead = admin). Idempotent. Director/host/owner only."""
    team = await cm.visible_team(db, ctx, ref)
    if not cm.sees_all(ctx):
        raise HubError(403, "only a director/host identity can sync the team room")
    if not team["room_id"]:
        raise HubError(409, "team has no room")
    ts, joined = now(), []
    async with db.write() as c:
        for m in await _members(db, team["id"]):
            if not m["agent_ready"]:
                continue
            if m.get("cloud"):
                if m["cloud_ok"]:
                    await cloud_members.join_room(c, team["room_id"], m["agent_id"])
                continue
            role = "admin" if m["agent_id"] == team["lead_agent_id"] else "member"
            # TASK-172: team members hear EVERY message in their team room (notify='all'), not only @mentions: the owner posting
            # "everyone react" without an @ must reach them. An existing 'mentions' row is raised; a deliberate 'none' is kept.
            cur = await c.execute(
                "INSERT INTO members(room_id, agent_id, role, joined_at, notify) VALUES (?,?,?,?,'all') ON CONFLICT(room_id, agent_id) DO NOTHING",
                (team["room_id"], m["agent_id"], role, ts),
            )
            await c.execute(
                "UPDATE members SET notify='all' WHERE room_id=? AND agent_id=? AND notify='mentions'",
                (team["room_id"], m["agent_id"]),
            )
            if cur.rowcount:
                joined.append(m["agent_id"])
            elif role == "admin":
                await c.execute(
                    "UPDATE members SET role='admin' WHERE room_id=? AND agent_id=? AND role='member'",
                    (team["room_id"], m["agent_id"]),
                )
        await audit(c, ctx.agent_id, "team.room_sync", team["id"], {"joined": joined})
    return {"room_id": team["room_id"], "joined": joined}


# --------------------------------------------------------------------------------- member state
async def report_member_state(
    db: Database,
    state: Any,
    ctx: AuthContext,
    ref: str,
    members: list[dict[str, Any]],
    host: str | None,
    pause: Any = None,
    rings: Any = None,
) -> dict[str, Any]:
    team = await cm.visible_team(db, ctx, ref)
    if not cm.sees_all(ctx):
        raise HubError(403, "only a director/host identity reports member state")
    if len(members) > MAX_MEMBERS:
        raise HubError(422, "too many members")
    active = {r["agent_id"] for r in await _active(db, team["id"])}
    ts, ok, ignored = now(), [], 0
    from hub.agents import ctx as agent_ctx

    now_dt = datetime.now(UTC)
    own = await agent_ctx.self_reports(
        db, [str(m.get("agent_id")) for m in members if m.get("agent_id")]
    )
    async with db.write() as c:
        for m in members:
            st = m.get("state")
            if st not in ("idle", "busy", "compacting", "paused", "down"):
                raise HubError(422, "state must be idle|busy|compacting|paused|down")
            pct = m.get("ctx_pct")
            if pct is not None and not (isinstance(pct, int) and 0 <= pct <= 100):
                raise HubError(422, "ctx_pct 0-100")
            if m.get("agent_id") not in active:
                ignored += 1
                continue
            # BRAIN-BLIND: one that may read the Brain and cannot is said on the System panel. A member that is down sends no
            # word, and its line goes: there is no session that could read anything
            if "brain" in m or st == "down":
                key = f"brain_blind:{m['agent_id']}"
                if m.get("brain") in ("missing", "silent"):
                    await c.execute(
                        "INSERT INTO hub_state(key, value, updated_at) VALUES (?,?,?) ON CONFLICT(key) DO UPDATE"
                        " SET value=excluded.value, updated_at=excluded.updated_at",
                        (key, m["brain"], ts),
                    )
                else:
                    await c.execute("DELETE FROM hub_state WHERE key=?", (key,))
            mine = own.get(m["agent_id"])
            if (
                mine
                and mine["ctx_pct"] is not None
                and agent_ctx.fresh_self(mine, now_dt)
                and agent_ctx.self_wins(float(mine["ctx_pct"]), None if pct is None else float(pct))
            ):  # TASK-194: a self-report younger than FRESH_SELF_S beats the supervisor's number, unless that reads > CLAMP_GAP points higher
                pct = int(round(float(mine["ctx_pct"])))
            w = m.get("working_on") or None
            if w is not None:
                w = str(w)[:200]
            who = m.get("identity")
            if who not in (None, "ok", "lost"):
                raise HubError(422, "identity must be ok|lost")
            bs = m.get("blocked_s") or 0
            if not isinstance(bs, int) or isinstance(bs, bool) or not 0 <= bs <= 86400:
                raise HubError(422, "blocked_s 0-86400")
            await c.execute(
                "INSERT INTO team_member_state(team_id, agent_id, state, ctx_pct, working_on, host, last_active, reported_at, identity,"
                " identity_since) VALUES (?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(team_id, agent_id) DO UPDATE SET state=excluded.state, ctx_pct=excluded.ctx_pct,"
                " working_on=excluded.working_on, host=excluded.host, reported_at=excluded.reported_at, identity=excluded.identity,"
                " identity_since=CASE WHEN excluded.identity IS team_member_state.identity THEN team_member_state.identity_since"
                " ELSE excluded.identity_since END,"
                " last_active=CASE WHEN excluded.state='busy' THEN excluded.reported_at ELSE team_member_state.last_active END",
                (team["id"], m["agent_id"], st, pct, w, host, ts if st == "busy" else None, ts, who, ts if who else None),
            )  # fmt: skip
            ok.append(m["agent_id"])
        if (
            team["mode"] != "adopted" or pause is not None
        ):  # a lead-set pause note on an adopted team is not the host's to clear
            await team_status.store_pause(
                c, team["id"], pause, ctx.agent_id
            )  # TASK-196: why/until when it paused (None clears)
    from hub.teams import blocked as team_blocked
    from hub.teams import identity as team_identity

    for m in (
        members
    ):  # TASK-214: in one long command while messages arrive: marked, and said once per episode
        if m.get("agent_id") not in ok:
            continue
        got = await team_blocked.judge(db, m["agent_id"], int(m.get("blocked_s") or 0))
        async with db.write() as c:
            before = await db.fetchone(
                "SELECT blocked_since FROM team_member_state WHERE team_id=? AND agent_id=?",
                (team["id"], m["agent_id"]),
            )
            await c.execute(
                "UPDATE team_member_state SET blocked_since=CASE WHEN ? IS NULL THEN NULL ELSE COALESCE(blocked_since, ?) END,"
                " blocked_waiting=? WHERE team_id=? AND agent_id=?",
                (got and got[0], got and got[0], got and got[1], team["id"], m["agent_id"]),
            )
        if got and before is not None and before["blocked_since"] is None:
            await team_blocked.announce(db, state, team, m["agent_id"], got[1])
    if state.settings.refusal_route:  # item 41: a turn that ended as a refusal of the model
        from hub.teams import refusals

        for m in members:
            if m.get("agent_id") in ok and m.get("refusals"):
                await refusals.told(db, state, team, m["agent_id"], m["refusals"])
    for m in members:  # TASK-204: the host relaunched a member to give it its identity back
        if m.get("identity_relaunched") is True and m.get("agent_id") in ok:
            await team_identity.note_relaunch(db, state, team, m["agent_id"])
    await cm.emit(
        state, db, "team.member_state", {"team_id": team["id"], "agent_ids": ok}, team["id"]
    )
    from hub.delivery import queue, quota

    if state.settings.quota_aware:  # TASK-237: members run without the user's status line
        for m in members:
            if m.get("agent_id") in ok and m.get("usage"):
                await quota.record_host(db, m["agent_id"], m["usage"])

    for m in members:  # TASK-213: how long turns take (after the write above: its own transaction)
        if m.get("agent_id") in ok:
            await queue.turn(db, m["agent_id"], str(m.get("state")))
    out = {
        "ok": True,
        "accepted": len(ok),
        "ignored": ignored,
        "live": await team_identity.live_map(db, sorted(active)),
    }
    if ok:  # TEAM-WAKE-FROM-START: who has no doorbell of its own; the host registers one for it
        marks = ",".join("?" * len(ok))
        bare = await db.fetchall(
            f"SELECT id FROM agents WHERE id IN ({marks}) AND kind='claude_code' AND wake IS NULL AND revoked_at IS NULL",
            tuple(sorted(ok)),
        )
        if bare:
            out["no_wake"] = [r["id"] for r in bare]
    if state.settings.wake_ladder:  # TASK-234 rung 3: whom this host should ring now
        from hub.delivery import ladder

        if isinstance(
            rings, dict
        ):  # DELIVERY-LOOP C: what became of the doorbells it was handed last time
            await ladder.record_rings(db, rings, set(ok))
        out["doorbells"] = await ladder.collect_doorbells(db, sorted(ok))
    if state.settings.team_dev_channel:
        out["team_dev_channel"] = True
    if state.settings.refusal_route:  # only then does a host look for refusals
        out["refusal_route"] = True
    if state.settings.pipeline_truth:
        out["pipeline_truth"] = True
    if state.settings.team_autocompact_pct:
        out["team_autocompact_pct"] = state.settings.team_autocompact_pct
    # SIGNIN-WARN: the names Ayman calls the accounts (HUB_PLAN_ACCOUNTS), for what the host tells him
    pairs = (x.partition("=") for x in state.settings.plan_accounts)
    out["account_names"] = {a.strip(): n.strip() for a, _, n in pairs if n.strip()}
    # COMPACT-ENFORCE: each member's `compact_at_pct` as the rules resolve it, for the host to compact an adopted team by
    out["compact_at"] = await _compact_at(db, sorted(active))
    if host and (folders := await card_folders.orders(db, team["id"], str(host))):
        out["card_folders"] = folders
    # BRAIN-BLIND: who may read the Brain now. The host's saved copy of a team is fetched only when the team is made or edited,
    # so a team older than this right, or a right given or taken since, reaches the member files through this list.
    from hub.teams.provision import may_read_brain

    out["brain"] = [a for a in sorted(active) if await may_read_brain(db, a)]
    return out


async def _compact_at(db: Database, agents_: list[str]) -> dict[str, int]:
    from hub.rules import service as rules

    out: dict[str, int] = {}
    for agent_id in agents_:
        try:
            value = await rules.value(db, agent_id, "compact_at_pct")
        except Exception:  # noqa: BLE001  one agent the rules cannot resolve never loses the report
            continue
        if isinstance(value, int):
            out[agent_id] = value
    return out


# ------------------------------------------------------------------------------------------ links
async def list_links(db: Database, ctx: AuthContext, ref: str) -> list[dict[str, Any]]:
    team = await cm.visible_team(db, ctx, ref)
    return [
        dict(r)
        for r in await db.fetchall(
            "SELECT id, team_id, url, label, added_by, created_at FROM team_links WHERE team_id=? ORDER BY created_at",
            (team["id"],),
        )
    ]


async def add_link(
    db: Database, state: Any, ctx: AuthContext, ref: str, url: str, label: str
) -> dict[str, Any]:
    team = await cm.visible_team(db, ctx, ref)
    if not re.match(r"^https?://[^\s]{3,1000}$", url or ""):
        raise HubError(422, "url must be http(s)")
    if not (1 <= len(label.strip()) <= 80):
        raise HubError(422, "label 1-80 characters")
    lid, ts = new_id(), now()
    async with db.write() as c:
        n = await db.fetchone("SELECT COUNT(*) n FROM team_links WHERE team_id=?", (team["id"],))
        assert n is not None  # an aggregate always returns a row
        if n["n"] >= MAX_LINKS:
            raise HubError(409, f"at most {MAX_LINKS} links")
        await c.execute(
            "INSERT INTO team_links(id, team_id, url, label, added_by, created_at) VALUES (?,?,?,?,?,?)",
            (lid, team["id"], url, label.strip(), ctx.agent_id, ts),
        )
        await audit(c, ctx.agent_id, "team.link.add", team["id"], {"id": lid})
    await cm.emit(state, db, "team.updated", {"team_id": team["id"]}, team["id"])
    return {
        "id": lid,
        "team_id": team["id"],
        "url": url,
        "label": label.strip(),
        "added_by": ctx.agent_id,
        "created_at": ts,
    }


async def delete_link(db: Database, state: Any, ctx: AuthContext, ref: str, link_id: str) -> None:
    team = await cm.visible_team(db, ctx, ref)
    row = await db.fetchone(
        "SELECT added_by FROM team_links WHERE id=? AND team_id=?", (link_id, team["id"])
    )
    if row is None:
        raise HubError(404, "link not found")
    if row["added_by"] != ctx.agent_id:
        await cm.need_manage(db, ctx, team)
    async with db.write() as c:
        await c.execute("DELETE FROM team_links WHERE id=?", (link_id,))
        await audit(c, ctx.agent_id, "team.link.delete", team["id"], {"id": link_id})
    await cm.emit(state, db, "team.updated", {"team_id": team["id"]}, team["id"])


# ------------------------------------------------------------------------------------- team_post
async def team_post(
    db: Database,
    state: Any,
    ctx: AuthContext,
    ref: str,
    text: str,
    mention: str | None = None,
    attachments: list[str] | None = None,
) -> dict[str, Any]:
    """Post into the team room, addressed to `mention` (default: the lead). A director that is not a member is joined first.
    `attachments` = ids of the sender's pending uploads (TASK-165): text may then be empty."""
    from hub.limits import get_limits
    from hub.messages import service as messages

    team = await cm.visible_team(db, ctx, ref)
    if not team["room_id"]:
        raise HubError(409, "team has no room yet")
    if (not text.strip() and not attachments) or len(text) > 4000:
        raise HubError(422, "text must be 1-4000 characters")
    if "hub:send" not in ctx.scopes and not cm.is_owner(ctx):
        raise HubError(403, "missing scope hub:send")
    target = mention or team["lead_agent_id"]
    if target:
        target = await alias.resolve(db, target)

    # a member of the team's ROOM can be addressed, in the team or not (TEXT-MENTION: a guest like Duet). Asked inside the writes
    # below: they may leave, or be revoked, at any moment before the message is stored.
    async def addressable(c: Any) -> None:
        if not target:
            return
        async with c.execute(
            "SELECT 1 FROM team_members WHERE team_id=? AND agent_id=? AND removed_at IS NULL"
            " UNION ALL SELECT 1 FROM members mem JOIN agents a ON a.id=mem.agent_id AND a.revoked_at IS NULL"
            " WHERE mem.room_id=? AND mem.agent_id=?",
            (team["id"], target, team["room_id"], target),
        ) as cur:
            if await cur.fetchone() is None:
                raise HubError(
                    422,
                    f"mention: {target} is not in the team's room. Add them with `invite`, DM them with `send`, or leave `mention` out",
                )

    ts = now()
    async with db.write() as c:
        await addressable(c)  # a refused post joins nobody
        await c.execute(
            "INSERT INTO members(room_id, agent_id, role, joined_at) VALUES (?,?,'member',?) ON CONFLICT(room_id, agent_id) DO NOTHING",
            (team["room_id"], ctx.agent_id, ts),
        )
    sent = await messages.send_message(
        db,
        ctx,
        team["room_id"],
        text,
        mentions=[target] if target else None,
        limits=get_limits(state),
        attachments=attachments or None,
        check=addressable,
    )
    await messages.notify_committed(state, db, sent, ctx.agent_id)
    said = ("mentioned_from_text", "not_in_room", "over_mention_limit", "mention_hint")
    return {"id": sent["id"], "seq": sent["seq"], **{k: sent[k] for k in said if k in sent}}
