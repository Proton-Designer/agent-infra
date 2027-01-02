"""Rules over the database: what is in force for an agent, the owner's edits (each validated and audited), activations and
schedules, the one change notice, and violations. The deciding is in hub/rules/resolve.py (pure).

Only the API (and, in-process, console code acting for Ayman) calls the writing functions: they take an `actor` and trust it."""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

import aiosqlite

from hub.console import timefmt
from hub.db.conn import Database
from hub.db.util import new_id, now
from hub.delivery import addressed, received
from hub.messages import system_posts
from hub.rooms.errors import HubError
from hub.rules import schedule
from hub.rules.catalog import CATALOG, CUSTOM_MAX, PLATFORMS, is_custom
from hub.rules.resolve import Agent, Mode, Rule, matches, one_line, resolve

log = logging.getLogger("hub.rules")

DEFAULT_ID = "default"
SCOPES = ("all", "platform", "team", "role", "team_role", "agent")
CONDITIONS = ("repo", "machine")
SOURCES = ("hook", "hub", "git")
CUSTOM_KEY = re.compile(r"^custom:[a-z0-9][a-z0-9-]{0,39}$")
WORD = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
ROLE_KEYS = ("lead", "manager", "engineer", "reviewer", "researcher", "custom")
NOTICE_FOR_DAYS = 14  # an agent that has not read its rules for longer has nothing old to correct


def _utc(at: datetime | None) -> datetime:
    return at or datetime.now(UTC)


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _when(text: str) -> datetime:
    return datetime.fromisoformat(text)


# ------------------------------------------------------------------------------------------------ the catalog
async def sync_catalog(db: Database) -> None:
    async with db.write() as c:
        await c.execute("DELETE FROM rule_catalog")
        for e in CATALOG.values():
            await c.execute(
                "INSERT INTO rule_catalog VALUES (?,?,?,?,?,?,?,?)",
                (
                    e.key,
                    e.title,
                    e.description,
                    e.value_type,
                    json.dumps(list(e.choices)),
                    json.dumps(e.default),
                    json.dumps(e.stricter),
                    json.dumps(e.enforcement()),
                ),
            )


def catalog() -> list[dict[str, Any]]:
    return [e.public() for e in CATALOG.values()]


# ------------------------------------------------------------------------------------------------ rows
def _rule(row: aiosqlite.Row) -> Rule:
    return Rule(
        row["id"],
        row["ruleset_id"],
        row["scope_kind"],
        row["scope_id"],
        row["rule_key"],
        json.loads(row["value"]),
        bool(row["locked"]),
        json.loads(row["conditions"]),
    )


def _rule_out(row: aiosqlite.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "ruleset": row["ruleset_id"],
        "scope_kind": row["scope_kind"],
        "scope_id": row["scope_id"] or None,
        "rule_key": row["rule_key"],
        "value": json.loads(row["value"]),
        "locked": bool(row["locked"]),
        "conditions": json.loads(row["conditions"]),
        "note": row["note"],
    }


def _day_names(mask: int) -> list[str]:
    return [d for i, d in enumerate(schedule.DAYS) if mask >> i & 1]


def _window(row: Mapping[str, Any] | aiosqlite.Row) -> schedule.Window:
    return schedule.Window(
        frozenset(i for i in range(7) if row["days"] >> i & 1),
        row["start_hhmm"],
        row["end_hhmm"],
        row["tz"],
    )


def _schedule_out(row: aiosqlite.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "ruleset": row["ruleset_id"],
        "target": row["target"],
        "days": _day_names(row["days"]),
        "start": row["start_hhmm"],
        "end": row["end_hhmm"],
        "tz": row["tz"],
        "enabled": bool(row["enabled"]),
    }


def _ends(row: aiosqlite.Row, schedules: Iterable[aiosqlite.Row]) -> datetime | None:
    """When an activation stops: a schedule's at its window end; a hand switch at its `until` or at the next boundary
    of an enabled schedule for the same target, whichever is first (counted from when both existed)."""
    until = _when(row["until"]) if row["until"] else None
    if row["source"] == "schedule":
        return until
    boundaries = [
        schedule.next_boundary([_window(s)], max(_when(row["started_at"]), _when(s["updated_at"])))
        for s in schedules
        if s["enabled"] and s["target"] == row["target"]
    ]
    return min([t for t in (*boundaries, until) if t is not None], default=None)


async def _activations(db: Database, at: datetime) -> list[dict[str, Any]]:
    """What is active now (hand "back to Default" holds are not activations and are left out)."""
    rows = await db.fetchall(
        "SELECT a.*, r.name FROM rule_activations a JOIN rulesets r ON r.id=a.ruleset_id"
        " WHERE a.ended_at IS NULL ORDER BY a.started_at, a.id"
    )
    schedules = await db.fetchall("SELECT * FROM rule_schedules")
    out = []
    for row in rows:
        ends = _ends(row, schedules)
        if ends is not None and ends <= at:
            continue
        out.append(
            {
                "ruleset": row["ruleset_id"],
                "name": row["name"],
                "target": row["target"],
                "started_at": row["started_at"],
                "until": _iso(ends) if ends else None,
                "source": row["source"],
                "by": row["by_id"],
            }
        )
    return out


async def activations(db: Database, at: datetime | None = None) -> list[dict[str, Any]]:
    return await _activations(db, _utc(at))


# ------------------------------------------------------------------------------------------------ one agent
def platform_of(agent_id: str, kind: str, wake: str | None) -> str:
    try:
        wake_type = (json.loads(wake) or {}).get("type") if wake else None
    except (ValueError, AttributeError):
        wake_type = None
    if wake_type == "codex" or agent_id.startswith("codex"):
        return "codex"
    if kind in ("claude_code", "subagent"):
        return "claude_code"
    if kind in ("claude_app", "claude_routine"):
        return "claude_ai"
    return "gemini" if kind == "gemini" else "other"


async def _agent(db: Database, agent_id: str, repo: str | None) -> tuple[Agent, list[str]]:
    """The facts resolve() needs, and which of the agent's teams still carry the TASK-248 no_subagents policy."""
    row = await db.fetchone("SELECT id, kind, machine, wake FROM agents WHERE id=?", (agent_id,))
    members = await db.fetchall(
        "SELECT m.team_id, m.role_key, t.policies FROM team_members m JOIN teams t ON t.id=m.team_id"
        " WHERE m.agent_id=? AND m.removed_at IS NULL AND t.status!='archived' ORDER BY m.team_id",
        (agent_id,),
    )
    if row is None:
        if not members:
            raise HubError(404, "no such agent")
        # a team member whose identity the provision run has not created yet: its settings are generated now
        row = {"kind": "claude_code", "machine": None, "wake": None}
    granted = await db.fetchall("SELECT role FROM role_holders WHERE agent_id=?", (agent_id,))
    forbidding = []
    for m in members:
        try:
            if json.loads(m["policies"] or "{}").get("no_subagents") is True:
                forbidding.append(m["team_id"])
        except (ValueError, AttributeError):
            pass
    roles = sorted({m["role_key"] for m in members} | {g["role"] for g in granted})
    agent = Agent(
        agent_id,
        platform_of(agent_id, row["kind"], row["wake"]),
        tuple(m["team_id"] for m in members),
        tuple(roles),
        row["machine"],
        repo,
        tuple(f"{m['team_id']}:{m['role_key']}" for m in members),
    )
    return agent, forbidding


def _policy_rules(default: list[Rule], forbidding: list[str]) -> list[Rule]:
    """A team's own "no subagents" setting is a locked rule even if no row says so. A Default row for the team without
    conditions (locked or not) says what the owner chose, so it stands instead."""
    return [
        Rule(f"policy:{t}", DEFAULT_ID, "team", t, "no_subagents", True, True)
        for t in forbidding
        if not any(
            r.key == "no_subagents"
            and r.scope_kind == "team"
            and r.scope_id == t
            and not r.conditions
            for r in default
        )
    ]


async def resolve_agent(
    db: Database,
    agent_id: str,
    repo: str | None = None,
    at: datetime | None = None,
    switch: tuple[str, str | None] | None = None,
) -> dict[str, Any]:
    """{hash, rules, text, active_modes, platform, teams, roles}: what `agent_id` is under right now."""
    agent, forbidding = await _agent(db, agent_id, repo)
    stored = [_rule(r) for r in await db.fetchall("SELECT * FROM rules")]
    default = [r for r in stored if r.ruleset == DEFAULT_ID]
    default += _policy_rules(default, forbidding)
    active = await _activations(db, _utc(at))
    if (
        switch is not None
    ):  # "what if": (target, ruleset id or None = back to default), nothing is written
        target, ruleset_id = switch
        active = [a for a in active if a["target"] != target]
        if ruleset_id is not None:
            named = await _ruleset_row(db, ruleset_id)
            active.append(
                {"ruleset": named["id"], "name": named["name"], "target": target,
                 "started_at": _iso(_utc(at)), "until": None, "source": "manual"}
            )  # fmt: skip
    modes = [
        Mode(
            a["ruleset"],
            a["name"],
            a["target"],
            a["started_at"],
            [r for r in stored if r.ruleset == a["ruleset"]],
        )
        for a in active
        if a["ruleset"] != DEFAULT_ID
    ]
    out = resolve(agent, default, modes, CATALOG)
    out["active_modes"] = [
        {k: a[k] for k in ("ruleset", "name", "target", "until", "source")}
        for a in active
        if a["target"] == "all" or a["target"].removeprefix("team:") in agent.teams
    ]
    out["platform"], out["teams"], out["roles"] = (
        agent.platform,
        list(agent.teams),
        list(agent.roles),
    )
    return out


async def for_agent(db: Database, agent_id: str) -> dict[str, str]:
    """What whoami and briefing carry: {rules_hash, rules_text}, noted as read. Never breaks the tool it rides on."""
    try:
        out = await resolve_agent(db, agent_id)
        await loaded(db, agent_id, out["hash"])
    except Exception:
        log.exception("rules: could not resolve for %s", agent_id)
        return {}
    return {"rules_hash": out["hash"], "rules_text": out["text"]}


async def value(db: Database, agent_id: str, key: str) -> Any:
    out = await resolve_agent(db, agent_id)
    return next((r["value"] for r in out["rules"] if r["key"] == key), None)


# ------------------------------------------------------------------------------------------------ the wake path
QUIET = "quiet_hours_no_wakes"
QUIET_TTL_S = 30  # how late a membership change may be noticed; rule edits, switches and schedules clear it at once
OWNER_STILL_WAITS_H = 24


def _forget(db: Database) -> None:
    db.__dict__.pop("quiet_cache", None)


async def _no_wakes(db: Database, agent_id: str) -> bool:
    # the usual case costs one look at the small rules table: nobody has such a rule, so nobody is resolved
    if not await db.fetchone(
        "SELECT 1 FROM rules WHERE rule_key=? AND value='true' LIMIT 1", (QUIET,)
    ):
        return False
    cache: dict[str, tuple[float, bool]] = db.__dict__.setdefault("quiet_cache", {})
    hit = cache.get(agent_id)
    if hit and hit[0] > time.monotonic():
        return hit[1]
    on = await value(db, agent_id, QUIET) is True
    cache[agent_id] = (time.monotonic() + QUIET_TTL_S, on)
    return on


async def is_quiet(db: Database, agent_id: str) -> bool:
    """THE question every wake, push and ring path asks: do the agent's rules say it is not to be woken now? (A caller that
    carries whole messages lets Ayman's own through; one that only rings uses hold_wake.) Never raises: in doubt, no."""
    if agent_id == "ayman":
        return False
    try:
        from hub.teams import cloud_members  # (at module level this is an import cycle)

        # a cloud member whose team is paused: no host of ours holds its rings back, so the hub does
        return await _no_wakes(db, agent_id) or await cloud_members.rests(db, agent_id)
    except Exception:
        log.exception("rules: could not tell whether %s may be woken", agent_id)
        return False


async def _owner_waits(db: Database, agent_id: str) -> bool:
    """A recent message of Ayman's own is unread by this agent."""
    since = _iso(datetime.now(UTC) - timedelta(hours=OWNER_STILL_WAITS_H))
    owner = await db.fetchone(
        "SELECT 1 FROM members mem JOIN rooms r ON r.id=mem.room_id"
        " JOIN messages m ON m.room_id=mem.room_id AND m.seq > mem.last_read_seq"
        " WHERE mem.agent_id=? AND m.sender_id='ayman' AND m.created_at > ? AND (mem.notify='all' OR "
        + addressed.addressed_sql("mem.agent_id")
        + f") AND NOT {received.read_sql('mem.agent_id')} LIMIT 1",
        (agent_id, since),
    )
    return owner is not None


async def hold_wake(db: Database, agent_id: str) -> bool:
    """True when the hub must not wake this agent now: its rules say no wakes, and no recent unread message of Ayman's own
    (owner_verified: the sender, stamped by the hub) is waiting for it. Never raises: in doubt the agent is woken."""
    # RM-6: asleep, its window is closed: nothing else rings it, its host opens it for what wakes. Ayman's own words keep
    # the path they had (they wake it too): so until the measured wakings have passed
    if await db.fetchone("SELECT 1 FROM asleep WHERE agent_id=?", (agent_id,)):
        return not await _owner_waits(db, agent_id)
    if not await is_quiet(db, agent_id):
        return False
    try:
        if await _owner_waits(db, agent_id):
            return False
        # nothing is kept to be sent later: only that this agent is owed a look when the rule lifts (quiet_over)
        if not await db.fetchone("SELECT 1 FROM rule_quiet_agents WHERE agent_id=?", (agent_id,)):
            async with db.write() as c:
                await c.execute(
                    "INSERT OR IGNORE INTO rule_quiet_agents(agent_id, since) VALUES (?,?)",
                    (agent_id, now()),
                )
        return True
    except Exception:
        log.exception("rules: could not tell whether %s may be woken", agent_id)
        return False


async def quiet_over(db: Database) -> list[str]:
    """Agents a wake was withheld from whose rule no longer holds. They stay listed until quiet_done()."""
    rows = await db.fetchall("SELECT agent_id FROM rule_quiet_agents ORDER BY since, agent_id")
    return [r["agent_id"] for r in rows if not await is_quiet(db, r["agent_id"])]


async def quiet_done(db: Database, agent_id: str) -> None:
    async with db.write() as c:
        await c.execute("DELETE FROM rule_quiet_agents WHERE agent_id=?", (agent_id,))


async def loaded(db: Database, agent_id: str, digest: str, repo: str | None = None) -> None:
    """The agent has just read these rules (for drift, and so it is only told about later changes)."""
    if agent_id in ("ayman", "system"):
        return
    row = await db.fetchone("SELECT * FROM rule_agent_state WHERE agent_id=?", (agent_id,))
    hour_ago = _iso(datetime.now(UTC) - timedelta(hours=1))
    if (
        row
        and (row["hash"], row["loaded_hash"], row["repo"]) == (digest, digest, repo)
        and row["loaded_at"] > hour_ago
    ):
        return
    async with db.write() as c:
        await c.execute(
            "INSERT INTO rule_agent_state(agent_id, hash, loaded_hash, loaded_at, repo) VALUES (?,?,?,?,?)"
            " ON CONFLICT(agent_id) DO UPDATE SET hash=excluded.hash, loaded_hash=excluded.loaded_hash,"
            " loaded_at=excluded.loaded_at, repo=excluded.repo",
            (agent_id, digest, digest, now(), repo),
        )


async def refresh_notices(
    db: Database, notifier: Any = None, at: datetime | None = None
) -> list[str]:
    """One system line to each agent whose rules are no longer what it read. Returns who was told."""
    when = _utc(at)
    rows = await db.fetchall(
        "SELECT s.* FROM rule_agent_state s JOIN agents a ON a.id=s.agent_id"
        " WHERE a.revoked_at IS NULL AND (a.expires_at IS NULL OR a.expires_at > ?) AND s.loaded_at > ?",
        (_iso(when), _iso(when - timedelta(days=NOTICE_FOR_DAYS))),
    )
    sent: list[tuple[str, str, int]] = []
    for row in rows:
        try:
            digest = (await resolve_agent(db, row["agent_id"], row["repo"], when))["hash"]
        except Exception:
            log.exception("rules: could not resolve for %s", row["agent_id"])
            continue
        if digest == row["hash"]:
            continue
        async with db.write() as c:
            cur = await c.execute(  # only if nobody (a read, another tick) moved it meanwhile
                "UPDATE rule_agent_state SET hash=? WHERE agent_id=? AND hash=?",
                (digest, row["agent_id"], row["hash"]),
            )
            if cur.rowcount != 1 or digest == row["loaded_hash"]:
                continue
            room, seq = await system_posts.insert_agent(
                c,
                row["agent_id"],
                f"Your rules changed (hash {digest[:8]}). Read them now: whoami, or GET /v1/rules/me.",
                {"alert": "rules_changed", "hash": digest},
            )
        sent.append((row["agent_id"], room, seq))
    if notifier is not None:
        for agent_id, room, seq in sent:
            await notifier.publish(room, seq, [agent_id])
    return [agent_id for agent_id, _, _ in sent]


# ------------------------------------------------------------------------------------------------ schedules at work
async def _reconcile(c: aiosqlite.Connection, db: Database, at: datetime) -> None:
    schedules = await db.fetchall("SELECT * FROM rule_schedules ORDER BY created_at, id")
    open_rows = {
        r["target"]: r
        for r in await db.fetchall("SELECT * FROM rule_activations WHERE ended_at IS NULL")
    }
    for target in sorted({s["target"] for s in schedules} | set(open_rows)):
        row = open_rows.get(target)
        if row is not None and row["source"] == "manual":
            ends = _ends(row, schedules)
            if ends is None or ends > at:
                continue  # what was chosen by hand stands
        want = None
        for s in schedules:
            if s["target"] == target and s["enabled"] and (end := _window(s).end_of(at)):
                want = (s["ruleset_id"], s["id"], _iso(end))
                break
        if row is not None:
            if (
                want
                and row["source"] == "schedule"
                and (row["ruleset_id"], row["schedule_id"], row["until"]) == want
            ):
                continue
            await c.execute(
                "UPDATE rule_activations SET ended_at=? WHERE id=?", (_iso(at), row["id"])
            )
        if want:
            await c.execute(
                "INSERT INTO rule_activations(id, ruleset_id, target, started_at, until, source, by_id, schedule_id)"
                " VALUES (?,?,?,?,?,'schedule','system',?)",
                (new_id(), want[0], target, _iso(at), want[2], want[1]),
            )


async def reconcile(db: Database, at: datetime | None = None) -> None:
    """Open and close activations as the schedules say. Safe to run at any time and as often as wanted."""
    async with db.write() as c:
        await _reconcile(c, db, _utc(at))
    _forget(db)


async def _changed(db: Database, notifier: Any, at: datetime | None = None) -> None:
    await reconcile(db, at)
    try:
        await refresh_notices(db, notifier, at)
    except Exception:  # the change is made; the tick tells whoever was missed
        log.exception("rules: change notices failed")


# ------------------------------------------------------------------------------------------------ validation
def _text(v: Any, field: str, limit: int, *, required: bool = False) -> str:
    if v is None and not required:
        return ""
    if not isinstance(v, str) or len(v) > limit or (required and not one_line(v)):
        raise HubError(
            422, f"{field}: {'1-' if required else 'at most '}{limit} characters of text"
        )
    return one_line(v)


def check_value(key: str, v: Any) -> Any:
    if is_custom(key):
        if not CUSTOM_KEY.match(key):
            raise HubError(422, "custom rule key: custom:<a-z, 0-9, ->, at most 40 after the colon")
        return _text(v, "value", CUSTOM_MAX, required=True)
    e = CATALOG.get(key)
    if e is None:
        raise HubError(422, "unknown rule_key")
    if e.value_type == "bool" and isinstance(v, bool):
        return v
    if e.value_type == "int" and type(v) is int and (e.min or 0) <= v <= (e.max or v):
        return v
    if e.value_type == "enum" and v in e.choices:
        return v
    want = {"bool": "true or false", "int": f"a whole number {e.min}-{e.max}"}.get(e.value_type)
    raise HubError(422, f"{key}: {want or 'one of ' + ', '.join(e.choices)}")


async def _team_exists(db: Database, team_id: str) -> bool:
    return bool(
        await db.fetchone("SELECT 1 FROM teams WHERE id=? AND status!='archived'", (team_id,))
    )


async def _scope(db: Database, kind: Any, sid: Any) -> tuple[str, str]:
    if kind not in SCOPES:
        raise HubError(422, f"scope_kind: one of {', '.join(SCOPES)}")
    if kind == "all":
        if sid:
            raise HubError(422, "scope 'all' takes no scope_id")
        return kind, ""
    if not isinstance(sid, str) or not sid:
        raise HubError(422, "scope_id is required")
    if kind == "team_role":
        # only a membership role can match, so a granted role name that no member can carry is refused
        team_id, _, role = sid.partition(":")
        ok = role in ROLE_KEYS and await _team_exists(db, team_id)
    elif kind == "platform":
        ok = sid in PLATFORMS
    elif kind == "team":
        ok = await _team_exists(db, sid)
    elif kind == "role":
        ok = sid in ROLE_KEYS or bool(await db.fetchone("SELECT 1 FROM roles WHERE name=?", (sid,)))
    else:
        ok = bool(
            await db.fetchone("SELECT 1 FROM agents WHERE id=? AND revoked_at IS NULL", (sid,))
        )
    if not ok:
        raise HubError(422, f"no such {kind}: {sid[:64]}")
    return kind, sid


def _conditions(v: Any) -> dict[str, str]:
    if v in (None, {}):
        return {}
    if not isinstance(v, dict) or set(v) - set(CONDITIONS):
        raise HubError(422, "conditions: {repo?, machine?}")
    out = {}
    for k, val in sorted(v.items()):
        if val in (None, ""):
            continue
        if not isinstance(val, str) or not WORD.match(val):
            raise HubError(422, f"conditions.{k}: a name (letters, digits, . _ -)")
        out[k] = val
    return out


async def _target(db: Database, target: Any) -> str:
    if target == "all":
        return target
    if (
        isinstance(target, str)
        and target.startswith("team:")
        and await _team_exists(db, target[5:])
    ):
        return target
    raise HubError(422, "target: 'all' or 'team:<existing team id>'")


async def _ruleset_row(db: Database, ref: Any) -> aiosqlite.Row:
    row = await db.fetchone(
        "SELECT * FROM rulesets WHERE id=? OR lower(name)=lower(?) ORDER BY id=? DESC",
        (str(ref), str(ref), str(ref)),
    )
    if row is None:
        raise HubError(404, "no such ruleset")
    return row


async def _record(
    c: aiosqlite.Connection,
    actor: str,
    action: str,
    kind: str,
    object_id: str,
    before: Any,
    after: Any,
) -> None:
    await c.execute(
        "INSERT INTO rule_audit VALUES (?,?,?,?,?,?,?,?)",
        (
            new_id(),
            now(),
            actor,
            action,
            kind,
            object_id,
            None if before is None else json.dumps(before),
            None if after is None else json.dumps(after),
        ),
    )


# ------------------------------------------------------------------------------------------------ rulesets and rules
async def rulesets(db: Database, at: datetime | None = None) -> list[dict[str, Any]]:
    sets = await db.fetchall("SELECT * FROM rulesets ORDER BY is_default DESC, created_at, name")
    rules = await db.fetchall("SELECT * FROM rules ORDER BY scope_kind, scope_id, rule_key, id")
    schedules = await db.fetchall("SELECT * FROM rule_schedules ORDER BY created_at, id")
    active = await _activations(db, _utc(at))
    return [
        {
            "id": s["id"],
            "name": s["name"],
            "description": s["description"],
            "is_default": bool(s["is_default"]),
            "rules": [_rule_out(r) for r in rules if r["ruleset_id"] == s["id"]],
            "schedules": [_schedule_out(r) for r in schedules if r["ruleset_id"] == s["id"]],
            "active_targets": [a["target"] for a in active if a["ruleset"] == s["id"]],
        }
        for s in sets
    ]


async def ruleset(db: Database, ref: str) -> dict[str, Any]:
    found = (await _ruleset_row(db, ref))["id"]
    return next(s for s in await rulesets(db) if s["id"] == found)


async def _free_name(db: Database, name: str, but: str = "") -> None:
    if await db.fetchone(
        "SELECT 1 FROM rulesets WHERE lower(name)=lower(?) AND id!=?", (name, but)
    ):
        raise HubError(409, "a ruleset with that name exists")


async def create_ruleset(db: Database, actor: str, body: Mapping[str, Any]) -> dict[str, Any]:
    name = _text(body.get("name"), "name", 60, required=True)
    description = _text(body.get("description"), "description", 300)
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40] or "mode"
    async with db.write() as c:
        await _free_name(db, name)
        taken = await db.fetchone("SELECT 1 FROM rulesets WHERE id=?", (slug,))
        rid = f"{slug}-{new_id()[-6:].lower()}" if taken else slug
        ts = now()
        await c.execute(
            "INSERT INTO rulesets(id, name, description, created_at, updated_at) VALUES (?,?,?,?,?)",
            (rid, name, description, ts, ts),
        )
        await _record(
            c, actor, "create", "ruleset", rid, None, {"name": name, "description": description}
        )
    return await ruleset(db, rid)


async def update_ruleset(
    db: Database, actor: str, ref: str, body: Mapping[str, Any]
) -> dict[str, Any]:
    async with db.write() as c:  # what is not in `body` stays as it is now, not as it was
        row = await _ruleset_row(db, ref)
        before = {"name": row["name"], "description": row["description"]}
        after = dict(before)
        if "name" in body:
            after["name"] = _text(body["name"], "name", 60, required=True)
            await _free_name(db, after["name"], row["id"])
        if "description" in body:
            after["description"] = _text(body["description"], "description", 300)
        await c.execute(
            "UPDATE rulesets SET name=?, description=?, updated_at=? WHERE id=?",
            (after["name"], after["description"], now(), row["id"]),
        )
        await _record(c, actor, "update", "ruleset", row["id"], before, after)
    return await ruleset(db, row["id"])


async def delete_ruleset(db: Database, actor: str, ref: str, notifier: Any = None) -> None:
    before = await ruleset(db, ref)
    if before["is_default"]:
        raise HubError(422, "the Default ruleset cannot be deleted")
    async with db.write() as c:
        await c.execute(
            "DELETE FROM rulesets WHERE id=?", (before["id"],)
        )  # rules, schedules, activations go too
        await _record(c, actor, "delete", "ruleset", before["id"], before, None)
    await _changed(db, notifier)


async def _mirror_policy(c: aiosqlite.Connection, db: Database, team_id: str) -> None:
    """The Teams page's no_subagents switch (TASK-248) shows what the Default ruleset says for the team."""
    on = await db.fetchone(
        "SELECT 1 FROM rules WHERE ruleset_id=? AND scope_kind='team' AND scope_id=? AND rule_key='no_subagents'"
        " AND value='true' AND conditions='{}'",
        (DEFAULT_ID, team_id),
    )
    await c.execute(
        "UPDATE teams SET policies=json_set(policies, '$.no_subagents', json(?)) WHERE id=? AND json_valid(policies)",
        ("true" if on else "false", team_id),
    )


def _is_team_switch(row: Mapping[str, Any] | aiosqlite.Row) -> bool:
    return (
        row["ruleset_id"] == DEFAULT_ID
        and row["scope_kind"] == "team"
        and row["rule_key"] == "no_subagents"
        and row["conditions"] == "{}"
    )


async def add_rule(
    db: Database, actor: str, ref: str, body: Mapping[str, Any], notifier: Any = None
) -> dict[str, Any]:
    rs = await _ruleset_row(db, ref)
    kind, sid = await _scope(db, body.get("scope_kind"), body.get("scope_id"))
    key = str(body.get("rule_key") or "")
    val = check_value(key, body.get("value"))
    locked = body.get("locked", False)
    if not isinstance(locked, bool):
        raise HubError(422, "locked: true or false")
    cond = json.dumps(_conditions(body.get("conditions")), sort_keys=True)
    note = _text(body.get("note"), "note", 500)
    rid, ts = new_id(), now()
    async with db.write() as c:
        if await db.fetchone(
            "SELECT 1 FROM rules WHERE ruleset_id=? AND scope_kind=? AND scope_id=? AND rule_key=? AND conditions=?",
            (rs["id"], kind, sid, key, cond),
        ):
            raise HubError(409, "that rule is already set for this layer: edit it instead")
        await c.execute(
            "INSERT INTO rules VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (rid, rs["id"], kind, sid, key, json.dumps(val), int(locked), cond, note, ts, ts),
        )
        row = await db.fetchone("SELECT * FROM rules WHERE id=?", (rid,))
        assert row is not None
        after = _rule_out(row)
        await _record(c, actor, "create", "rule", rid, None, after)
        if _is_team_switch(row):
            await _mirror_policy(c, db, sid)
    await _changed(db, notifier)
    return after


async def update_rule(
    db: Database, actor: str, rule_id: str, body: Mapping[str, Any], notifier: Any = None
) -> dict[str, Any]:
    """value, locked, conditions and note; to move a rule to another layer or key, delete it and add one."""
    if set(body) - {"value", "locked", "conditions", "note"}:
        raise HubError(422, "only value, locked, conditions and note can change")
    async with db.write() as c:
        row = await db.fetchone("SELECT * FROM rules WHERE id=?", (rule_id,))
        if row is None:
            raise HubError(404, "no such rule")
        before = _rule_out(row)
        val = check_value(row["rule_key"], body["value"]) if "value" in body else before["value"]
        locked = body.get("locked", before["locked"])
        if not isinstance(locked, bool):
            raise HubError(422, "locked: true or false")
        cond = (
            json.dumps(_conditions(body["conditions"]), sort_keys=True)
            if "conditions" in body
            else row["conditions"]
        )
        note = _text(body["note"], "note", 500) if "note" in body else row["note"]
        if cond != row["conditions"] and await db.fetchone(
            "SELECT 1 FROM rules WHERE ruleset_id=? AND scope_kind=? AND scope_id=? AND rule_key=? AND conditions=?",
            (row["ruleset_id"], row["scope_kind"], row["scope_id"], row["rule_key"], cond),
        ):
            raise HubError(409, "that rule is already set for this layer")
        await c.execute(
            "UPDATE rules SET value=?, locked=?, conditions=?, note=?, updated_at=? WHERE id=?",
            (json.dumps(val), int(locked), cond, note, now(), rule_id),
        )
        new = await db.fetchone("SELECT * FROM rules WHERE id=?", (rule_id,))
        assert new is not None
        after = _rule_out(new)
        await _record(c, actor, "update", "rule", rule_id, before, after)
        if _is_team_switch(row) or _is_team_switch(new):
            await _mirror_policy(c, db, row["scope_id"])
    await _changed(db, notifier)
    return after


async def delete_rule(db: Database, actor: str, rule_id: str, notifier: Any = None) -> None:
    async with db.write() as c:
        row = await db.fetchone("SELECT * FROM rules WHERE id=?", (rule_id,))
        if row is None:
            raise HubError(404, "no such rule")
        await c.execute("DELETE FROM rules WHERE id=?", (rule_id,))
        await _record(c, actor, "delete", "rule", rule_id, _rule_out(row), None)
        if _is_team_switch(row):
            await _mirror_policy(c, db, row["scope_id"])
    await _changed(db, notifier)


async def sync_team_policy(
    db: Database, actor: str, team_id: str, on: bool, notifier: Any = None
) -> None:
    """The Teams page changed no_subagents: make the Default ruleset say the same."""
    row = await db.fetchone(
        "SELECT * FROM rules WHERE ruleset_id=? AND scope_kind='team' AND scope_id=? AND rule_key='no_subagents'"
        " AND conditions='{}'",
        (DEFAULT_ID, team_id),
    )
    if on and row is None:
        body = {
            "scope_kind": "team",
            "scope_id": team_id,
            "rule_key": "no_subagents",
            "value": True,
            "locked": True,
        }
        try:
            await add_rule(db, actor, DEFAULT_ID, body, notifier)
        except HubError as e:
            if e.status_code != 409:
                raise
            # another switch-on at the same moment made it: this one finds it there
            await sync_team_policy(db, actor, team_id, on, notifier)
    elif on and row is not None:
        await update_rule(db, actor, row["id"], {"value": True, "locked": True}, notifier)
    elif row is not None:
        await delete_rule(db, actor, row["id"], notifier)


# ------------------------------------------------------------------------------------------------ schedules
async def schedules(db: Database) -> list[dict[str, Any]]:
    return [
        _schedule_out(r)
        for r in await db.fetchall("SELECT * FROM rule_schedules ORDER BY created_at, id")
    ]


async def _schedule_fields(
    db: Database, body: Mapping[str, Any], old: aiosqlite.Row | None
) -> dict[str, Any]:
    have: dict[str, Any] = (
        dict(old) if old is not None else {"tz": timefmt.zone_name(), "enabled": 1}
    )
    if "ruleset" in body:
        rs = await _ruleset_row(db, body["ruleset"])
        if rs["is_default"]:
            raise HubError(422, "the Default ruleset is always in force: schedule a mode")
        have["ruleset_id"] = rs["id"]
    if "target" in body:
        have["target"] = await _target(db, body["target"])
    if "days" in body:
        days = body["days"]
        if not isinstance(days, list) or any(d not in schedule.DAYS for d in days):
            raise HubError(422, "days: a list of mon..sun")
        have["days"] = sum(1 << schedule.DAYS.index(d) for d in set(days))
    for field, column in (("start", "start_hhmm"), ("end", "end_hhmm"), ("tz", "tz")):
        if field in body:
            have[column] = str(body[field])
    if "enabled" in body:
        if not isinstance(body["enabled"], bool):
            raise HubError(422, "enabled: true or false")
        have["enabled"] = int(body["enabled"])
    missing = [
        k for k in ("ruleset_id", "target", "days", "start_hhmm", "end_hhmm") if k not in have
    ]
    if missing:
        raise HubError(422, "ruleset, target, days, start and end are required")
    try:
        _window(have)
    except ValueError as e:
        raise HubError(422, str(e)) from e
    return have


async def _no_overlap(db: Database, have: Mapping[str, Any], but: str) -> None:
    if not have["enabled"]:
        return
    mine = _window(have)
    for other in await db.fetchall(
        "SELECT * FROM rule_schedules WHERE target=? AND enabled=1 AND id!=?", (have["target"], but)
    ):
        if schedule.overlaps(mine, _window(other), datetime.now(UTC)):
            rs = await _ruleset_row(db, other["ruleset_id"])
            raise HubError(
                409,
                f"overlaps the {rs['name']} schedule {other['start_hhmm']}-{other['end_hhmm']} for the same target",
            )


async def save_schedule(
    db: Database,
    actor: str,
    body: Mapping[str, Any],
    schedule_id: str | None = None,
    notifier: Any = None,
) -> dict[str, Any]:
    """Create (no id) or change a schedule. Two enabled schedules of one target may not overlap."""
    async with db.write() as c:
        old = None
        if schedule_id is not None:
            old = await db.fetchone("SELECT * FROM rule_schedules WHERE id=?", (schedule_id,))
            if old is None:
                raise HubError(404, "no such schedule")
        have = await _schedule_fields(db, body, old)
        sid = schedule_id or new_id()
        await _no_overlap(db, have, sid)
        ts = now()
        await c.execute(
            "INSERT INTO rule_schedules(id, ruleset_id, target, days, start_hhmm, end_hhmm, tz, enabled, created_at,"
            " updated_at) VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET ruleset_id=excluded.ruleset_id,"
            " target=excluded.target, days=excluded.days, start_hhmm=excluded.start_hhmm, end_hhmm=excluded.end_hhmm,"
            " tz=excluded.tz, enabled=excluded.enabled, updated_at=excluded.updated_at",
            (
                sid,
                have["ruleset_id"],
                have["target"],
                have["days"],
                have["start_hhmm"],
                have["end_hhmm"],
                have["tz"],
                have["enabled"],
                have.get("created_at", ts),
                ts,
            ),
        )
        new = await db.fetchone("SELECT * FROM rule_schedules WHERE id=?", (sid,))
        assert new is not None
        after = _schedule_out(new)
        await _record(
            c,
            actor,
            "update" if old else "create",
            "schedule",
            sid,
            _schedule_out(old) if old else None,
            after,
        )
    await _changed(db, notifier)
    return after


async def delete_schedule(db: Database, actor: str, schedule_id: str, notifier: Any = None) -> None:
    async with db.write() as c:
        row = await db.fetchone("SELECT * FROM rule_schedules WHERE id=?", (schedule_id,))
        if row is None:
            raise HubError(404, "no such schedule")
        await c.execute("DELETE FROM rule_schedules WHERE id=?", (schedule_id,))
        await _record(c, actor, "delete", "schedule", schedule_id, _schedule_out(row), None)
    await _changed(db, notifier)


# ------------------------------------------------------------------------------------------------ switching by hand
async def _end_open(c: aiosqlite.Connection, db: Database, target: str, at: datetime) -> str | None:
    row = await db.fetchone(
        "SELECT * FROM rule_activations WHERE target=? AND ended_at IS NULL", (target,)
    )
    if row is None:
        return None
    await c.execute("UPDATE rule_activations SET ended_at=? WHERE id=?", (_iso(at), row["id"]))
    return row["ruleset_id"]


async def activate(
    db: Database,
    actor: str,
    ref: Any,
    target: Any,
    until: Any = None,
    notifier: Any = None,
    at: datetime | None = None,
) -> list[dict[str, Any]]:
    """Switch `target` to a mode by hand, until `until` or the next schedule boundary for that target."""
    when = _utc(at)
    rs = await _ruleset_row(db, ref)
    if rs["is_default"]:
        return await deactivate(db, actor, target, notifier, at)
    target = await _target(db, target)
    ends = None
    if until not in (None, ""):
        try:
            parsed = datetime.fromisoformat(str(until))
        except ValueError as e:
            raise HubError(422, "until: an ISO time with a zone, e.g. 2026-11-28T08:00:00Z") from e
        if parsed.tzinfo is None or parsed <= when:
            raise HubError(422, "until: a future time with a zone (…Z or an offset)")
        ends = _iso(parsed)
    async with db.write() as c:
        before = await _end_open(c, db, target, when)
        await c.execute(
            "INSERT INTO rule_activations(id, ruleset_id, target, started_at, until, source, by_id)"
            " VALUES (?,?,?,?,?,'manual',?)",
            (new_id(), rs["id"], target, _iso(when), ends, actor),
        )
        await _record(
            c,
            actor,
            "activate",
            "activation",
            target,
            {"ruleset": before},
            {"ruleset": rs["id"], "until": ends},
        )
    await _changed(db, notifier, when)
    return await _activations(db, when)


async def deactivate(
    db: Database, actor: str, target: Any, notifier: Any = None, at: datetime | None = None
) -> list[dict[str, Any]]:
    """Back to Default for `target`. Inside a schedule window that choice holds until the window's next boundary."""
    when = _utc(at)
    target = await _target(db, target)
    async with db.write() as c:
        before = await _end_open(c, db, target, when)
        enabled = await db.fetchall(
            "SELECT * FROM rule_schedules WHERE target=? AND enabled=1", (target,)
        )
        if any(_window(s).contains(when) for s in enabled):
            await c.execute(
                "INSERT INTO rule_activations(id, ruleset_id, target, started_at, source, by_id)"
                " VALUES (?,NULL,?,?,'manual',?)",
                (new_id(), target, _iso(when), actor),
            )
        await _record(
            c, actor, "deactivate", "activation", target, {"ruleset": before}, {"ruleset": None}
        )
    await _changed(db, notifier, when)
    return await _activations(db, when)


# ------------------------------------------------------------------------------------------------ looking
async def preview(db: Database, agent_id: str, repo: str | None = None) -> dict[str, Any]:
    row = await db.fetchone("SELECT * FROM rule_agent_state WHERE agent_id=?", (agent_id,))
    # no repo given: the one the agent last read with, so the two hashes compare like with like
    out = await resolve_agent(db, agent_id, repo or (row["repo"] if row else None))
    out["agent"] = agent_id
    out["loaded_hash"] = row["loaded_hash"] if row else None
    out["loaded_at"] = row["loaded_at"] if row else None
    return out


async def preview_switch(db: Database, target: Any, ref: Any) -> dict[str, Any]:
    """What a switch of `target` to ruleset `ref` (None or Default = back to default) would change: every agent under the
    target resolved as it is now and as it would be, so a rule a more specific one beats is not reported."""
    target = await _target(db, target)
    ruleset_id = None
    if ref not in (None, ""):
        row = await _ruleset_row(db, ref)
        ruleset_id = None if row["is_default"] else row["id"]
    kind, sid = ("all", None) if target == "all" else ("team", target.removeprefix("team:"))
    under = (await affects(db, kind, sid))["agents"]
    repos = {
        r["agent_id"]: r["repo"]
        for r in await db.fetchall("SELECT agent_id, repo FROM rule_agent_state")
    }
    changed: list[str] = []
    tally: dict[str, int] = {}
    for agent_id in under:
        before = await resolve_agent(db, agent_id, repos.get(agent_id))
        after = await resolve_agent(db, agent_id, repos.get(agent_id), switch=(target, ruleset_id))
        was = {r["key"]: r for r in before["rules"]}
        will = {r["key"]: r for r in after["rules"]}
        differs = False
        for key in sorted(set(was) | set(will)):
            a, b = was.get(key), will.get(key)
            if a and b and (a["value"], a["locked"]) == (b["value"], b["locked"]):
                continue
            differs = True
            what = "starts" if a is None else "stops" if b is None else "changes"
            entry = [what, key, (b or a or {})["title"], a and a["value"], b and b["value"]]
            line = json.dumps(entry)
            tally[line] = tally.get(line, 0) + 1
        if differs:
            changed.append(agent_id)
    fields = ("kind", "key", "title", "before", "after")
    changes = [
        {**dict(zip(fields, json.loads(line), strict=True)), "agents": n}
        for line, n in sorted(tally.items())
    ]
    return {"count": len(changed), "agents": changed, "changes": changes}


async def affects(
    db: Database, scope_kind: Any, scope_id: Any, conditions: Any = None, locked: bool = False
) -> dict[str, Any]:
    """Which live agents a rule at this layer would apply to."""
    kind, sid = await _scope(db, scope_kind, scope_id)
    cond = _conditions(conditions)
    rows = await db.fetchall(
        "SELECT id FROM agents WHERE revoked_at IS NULL AND (expires_at IS NULL OR expires_at > ?)"
        " AND kind NOT IN ('human','system') ORDER BY id",
        (now(),),
    )
    hit = []
    for r in rows:
        agent, _ = await _agent(
            db, r["id"], cond.get("repo")
        )  # a repo condition: whoever could work there
        if matches(kind, sid, cond, agent, locked):
            hit.append(r["id"])
    return {"count": len(hit), "agents": hit}


async def audit_log(db: Database, limit: int = 100) -> list[dict[str, Any]]:
    rows = await db.fetchall(
        "SELECT * FROM rule_audit ORDER BY at DESC, id DESC LIMIT ?", (max(1, min(limit, 500)),)
    )
    return [
        {
            **{k: r[k] for k in ("id", "at", "actor", "action", "object_kind", "object_id")},
            "before": json.loads(r["before"]) if r["before"] else None,
            "after": json.loads(r["after"]) if r["after"] else None,
        }
        for r in rows
    ]


async def record_violation(
    db: Database, agent_id: str, rule_key: str, detail: str, source: str
) -> str:
    if source not in SOURCES:
        raise HubError(422, f"source: one of {', '.join(SOURCES)}")
    if rule_key not in CATALOG and not CUSTOM_KEY.match(rule_key):
        raise HubError(422, "unknown rule_key")
    vid = new_id()
    async with db.write() as c:
        await c.execute(
            "INSERT INTO rule_violations VALUES (?,?,?,?,?,?)",
            (vid, agent_id, rule_key, one_line(detail)[:500], source, now()),
        )
    return vid


async def violations(
    db: Database, agent_id: str | None = None, limit: int = 100
) -> list[dict[str, Any]]:
    where, params = ("WHERE agent_id=?", (agent_id,)) if agent_id else ("", ())
    rows = await db.fetchall(
        f"SELECT * FROM rule_violations {where} ORDER BY at DESC, id DESC LIMIT ?",  # noqa: S608 (fixed text)
        (*params, max(1, min(limit, 500))),
    )
    return [dict(r) for r in rows]
