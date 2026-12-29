# pyright: reportOptionalSubscript=false

"""Shared pieces of the teams package (docs/80-agent-teams-api.md): permissions, events, validation."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import unicodedata
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

from hub.auth.deps import AuthContext
from hub.console import timefmt
from hub.db.conn import Database
from hub.rooms.errors import HubError

log = logging.getLogger("hub.teams")

COLORS = ("blue", "green", "amber", "red", "violet", "teal", "pink", "slate")
KINDS = ("claude_code", "claude_cloud", "external")
TEAM_STATUSES = ("provisioning", "running", "paused", "stopped", "archived", "failed")
ROLE_KEYS = ("lead", "manager", "engineer", "reviewer", "researcher", "custom")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
SLUG = re.compile(r"^[a-z][a-z0-9-]{1,39}$")
HOST = re.compile(r"^[a-z][a-z0-9-]{0,39}$")
AGENT_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
STAGES = ("backlog", "in_progress", "blocked", "review", "complete")
PRIORITIES = ("low", "normal", "high", "urgent")
PRIVILEGED = ("owner", "local")
STALE_REPORT_S = 90


def is_owner(ctx: AuthContext) -> bool:
    return ctx.tier == "owner"


def is_admin(ctx: AuthContext) -> bool:
    return "admin" in ctx.scopes


def is_director(ctx: AuthContext) -> bool:
    """Holds hub:directives: may write directives for the team(s) it leads (see can_write_directive)."""
    return "hub:directives" in ctx.scopes and ctx.tier in PRIVILEGED


def has_teams_scope(ctx: AuthContext) -> bool:
    """Holds hub:teams (owner/local tiers only): team-wide powers over EVERY team (Jarvis orchestrator, the provisioner)."""
    return "hub:teams" in ctx.scopes and ctx.tier in PRIVILEGED


def sees_all(ctx: AuthContext) -> bool:
    """Team-wide powers: owner, admin or hub:teams. A lead's hub:directives does NOT give this."""
    return is_owner(ctx) or is_admin(ctx) or has_teams_scope(ctx)


def need_tasks(ctx: AuthContext) -> None:
    if not is_owner(ctx) and "hub:tasks" not in ctx.scopes:
        raise HubError(403, "missing scope hub:tasks")


async def can_write_directive(db: Database, ctx: AuthContext, team_id: str | None) -> bool:
    """Owner/admin/hub:teams: any. hub:directives alone: only for a team the caller LEADS."""
    t = await team_row(db, team_id) if team_id else None
    if sees_all(ctx):
        return (
            await sees_team(db, ctx, t) if host_bound(ctx) else True
        )  # a supervisor: its own machine's teams only
    if not is_director(ctx) or t is None:
        return False
    return await is_lead(db, ctx, t)


async def member_of(db: Database, team_id: str, agent_id: str) -> Any:
    return await db.fetchone(
        "SELECT * FROM team_members WHERE team_id=? AND agent_id=? AND removed_at IS NULL",
        (team_id, agent_id),
    )


async def team_row(db: Database, team_id: str) -> Any:
    return await db.fetchone("SELECT * FROM teams WHERE id=?", (team_id,))


def host_bound(ctx: AuthContext) -> bool:
    """A host's supervisor identity (hub:provision, not admin, not the owner): its team powers stop at its own machine."""
    return "hub:provision" in ctx.scopes and "admin" not in ctx.scopes and not is_owner(ctx)


async def own_machine(db: Database, ctx: AuthContext) -> str | None:
    row = await db.fetchone(
        "SELECT machine FROM agents WHERE id=? AND revoked_at IS NULL", (ctx.agent_id,)
    )
    return str(row["machine"]) if row and row["machine"] else None


async def sees_team(db: Database, ctx: AuthContext, team: Any) -> bool:
    """sees_all, but a host's supervisor token (hub:teams reaches every team) reaches only the teams of its OWN machine. Every
    service-layer check of "may this caller act on this team" goes through here (REST, MCP and the console share it)."""
    if not sees_all(ctx):
        return False
    if not host_bound(ctx):
        return True
    own = await own_machine(
        db, ctx
    )  # a token with no machine is no host's supervisor (the setup flow always sets one): as before
    return own is None or (team is not None and team["host"] == own)


async def visible_team(db: Database, ctx: AuthContext, ref: str) -> Any:
    """The team row if the caller may see it, else 404 (same answer as a missing team: no probing).
    `ref` is an id or an exact (case-insensitive) name."""
    row = await db.fetchone("SELECT * FROM teams WHERE id=?", (ref,))
    if row is None:
        row = await db.fetchone(
            "SELECT * FROM teams WHERE lower(name)=lower(?) AND status!='archived'", (ref,)
        )
    if row is None:
        raise HubError(404, "team not found")
    if await member_of(db, row["id"], ctx.agent_id) or await sees_team(db, ctx, row):
        return row
    raise HubError(404, "team not found")


async def is_lead(db: Database, ctx: AuthContext, team: Any) -> bool:
    return team["lead_agent_id"] == ctx.agent_id and bool(
        await member_of(db, team["id"], ctx.agent_id)
    )


async def can_manage(db: Database, ctx: AuthContext, team: Any) -> bool:
    return await sees_team(db, ctx, team) or await is_lead(db, ctx, team)


async def need_manage(db: Database, ctx: AuthContext, team: Any) -> None:
    if not await can_manage(db, ctx, team):
        raise HubError(403, "only the owner, an admin, a director or the team lead can do this")


def check_home_dir_value(v: Any) -> str:
    """Hub-side shape check of a team home_dir (the host re-validates against its allowed roots): absolute, no NUL, no `..`."""
    if not isinstance(v, str) or not v.startswith("/") or len(v) > 400 or "\x00" in v:
        raise HubError(422, "home_dir must be an absolute path of at most 400 characters")
    if ".." in v.split("/"):
        raise HubError(422, "home_dir must not contain '..'")
    return v


def loads(s: str | None, default: Any) -> Any:
    try:
        return json.loads(s) if s else default
    except ValueError:
        return default


# ---------------------------------------------------------------------------------------- events
RESYNC = "resync"  # sentinel event type: this subscriber lost events and must reconnect


class Bus:
    """In-process fan-out of team events to the console / SSE (ids only, no content). Bounded queues:
    a slow subscriber is flagged overflowed instead of growing without limit."""

    def __init__(self) -> None:
        self._subs: set[asyncio.Queue[tuple[str, dict[str, Any]]]] = set()

    def publish(self, type_: str, data: dict[str, Any]) -> None:
        for q in list(self._subs):
            try:
                q.put_nowait((type_, data))
            except asyncio.QueueFull:
                # A slow consumer: events were lost, so it must resync. Drop the oldest item to make room for a sentinel
                # and unsubscribe it; every consumer ends its stream on the sentinel and the client reconnects.
                self._subs.discard(q)
                with contextlib.suppress(asyncio.QueueEmpty, asyncio.QueueFull):
                    q.get_nowait()
                    q.put_nowait((RESYNC, {"reason": "overflow"}))

    def open(self) -> asyncio.Queue[tuple[str, dict[str, Any]]]:
        q: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue(500)
        self._subs.add(q)  # registered NOW, so nothing published after this call is missed
        return q

    def close(self, q: asyncio.Queue[tuple[str, dict[str, Any]]]) -> None:
        self._subs.discard(q)

    async def subscribe(self) -> AsyncIterator[tuple[str, dict[str, Any]]]:
        q = self.open()
        try:
            while True:
                yield await q.get()
        finally:
            self.close(q)


BUS = Bus()


async def emit(
    state: Any, db: Database, type_: str, data: dict[str, Any], team_id: str | None = None
) -> None:
    """Notifier event to the owner(s) and the team's members, plus the in-process bus. Never raises."""
    try:
        BUS.publish(type_, data)
        notifier = getattr(state, "notifier", None)
        if notifier is None:
            return
        ids = {
            r["id"]
            for r in await db.fetchall(
                "SELECT id FROM agents WHERE trust_tier='owner' AND revoked_at IS NULL"
            )
        }
        if team_id:
            ids |= {
                r["agent_id"]
                for r in await db.fetchall(
                    "SELECT agent_id FROM team_members WHERE team_id=? AND removed_at IS NULL",
                    (team_id,),
                )
            }
        await notifier.emit(type_, data, sorted(ids))
    except Exception:
        log.exception("team event failed", extra={"type": type_})


TITLE_MAX = 60
TITLE_MSG = "title max 60 chars; put the rest in details"


def clean_text(value: str | None) -> str | None:
    """The one normal form of directive text, applied by the service to every writer (REST, MCP, console) before it is stored or
    compared: LF line ends, no trailing blanks on a line or around the whole. Nothing left = None. A browser sends a textarea back with
    CRLF; without this an untouched field looked edited, and an agent's text became its editor's (TASK-210B)."""
    if value is None:
        return None
    lines = value.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return "\n".join(line.rstrip() for line in lines).strip() or None


def check_title(title: Any) -> str:
    """The one title rule for tasks and directives (TASK-195): 1-60 characters after trimming, long text goes in details."""
    t = title.strip() if isinstance(title, str) else ""
    if not t:
        raise HubError(422, "title is required (max 60 chars; put the rest in details)")
    # one line, for every writer: a browser silently drops line breaks from a title field, which made an untouched title look edited
    if any(unicodedata.category(ch) in ("Cc", "Zl", "Zp") for ch in t):
        raise HubError(422, "a title is one line: no line breaks, tabs or control characters")
    if len(t) > TITLE_MAX:
        raise HubError(422, TITLE_MSG)
    return t


def due(value: Any) -> str | None:
    """The one meaning of a due_at, for directives and tasks, as it is stored (UTC): a date without a time is the END of that day where
    Ayman is; a time keeps its zone, and one without a zone is UTC."""
    if value is None:
        return None
    text = value.strip() if isinstance(value, str) else ""
    try:
        d = timefmt.day_given(text, end=True) or datetime.fromisoformat(text.replace("Z", "+00:00"))
        d = (d if d.tzinfo else d.replace(tzinfo=UTC)).astimezone(UTC)
    except (ValueError, OverflowError):
        raise HubError(422, "due_at must be ISO-8601, such as 2027-01-15 or 2027-01-15T17:00-06:00") from None  # fmt: skip
    return d.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def due_kept(value: str | None) -> str | None:
    """A due_at as it is read back: older rows hold it as it was given (a date alone, a time in another zone)."""
    try:
        return due(value)
    except HubError:
        return value
