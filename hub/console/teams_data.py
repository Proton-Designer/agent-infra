"""Console data layer for agent teams, directives and the team pipeline (docs/80-agent-teams.md §6, TASK-152).

The console talks to ONE interface (`TeamsSource`). `FixtureTeams` is an in-memory implementation seeded with realistic data: it
drives the UI before eng2's tables land (TASK-150) and the screenshots/tests. `EmptyTeams` is what a hub without the teams service
shows (empty states, nothing invented). A database-backed source implements the same methods once the service exists.

Every value that reaches a template is plain data (str/int/list/dict); free text is rendered autoescaped, never as HTML."""

from __future__ import annotations

import asyncio
import copy
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from hub.teams.pipeline import MOVES

COLORS = ("green", "blue", "violet", "amber", "red", "teal", "slate", "pink")
MODELS = ("fable", "opus", "sonnet", "haiku")
EFFORTS = ("low", "medium", "high", "max")
STAGES = ("backlog", "in_progress", "blocked", "review", "complete")
STAGE_LABEL = {
    "backlog": "Backlog",
    "in_progress": "In progress",
    "blocked": "Blocked",
    "review": "Review",
    "complete": "Complete",
}
SLUG = re.compile(r"^[a-z][a-z0-9-]{1,30}$")
HOSTS = (("mini", "Mac mini"), ("macbook", "MacBook"))
TEMPLATES = {
    "lead2": (
        "Lead + 2 engineers",
        [
            ("lead", "Lead", None, "opus"),
            ("engineer", "Engineer 1", 0, "sonnet"),
            ("engineer", "Engineer 2", 0, "sonnet"),
        ],
    ),
    "cos": (
        "Chief of staff, 2 managers, 2 engineers each",
        [
            ("lead", "Chief of staff", None, "opus"),
            ("manager", "Manager 1", 0, "opus"),
            ("manager", "Manager 2", 0, "opus"),
            ("engineer", "Engineer 1a", 1, "sonnet"),
            ("engineer", "Engineer 1b", 1, "sonnet"),
            ("engineer", "Engineer 2a", 2, "sonnet"),
            ("engineer", "Engineer 2b", 2, "sonnet"),
        ],
    ),
    "solo": ("Solo agent", [("lead", "Agent", None, "sonnet")]),
    "custom": ("Custom (start with a lead)", [("lead", "Lead", None, "opus")]),
}
POLICY_DEFAULTS: dict[str, Any] = {
    "compaction_lead": "55",
    "compaction_members": "55",
    "compaction_mode": "checkpoint",
    "usage_monitor": "95",
    "weekly_guard": "off",
    "permission": "bypass_gate",
    "desktop": "denied",
    "max_busy": "all",
    "reports_to": "ayman",
    "quiet_hours": "23:00-07:00",
    "hard_stop": "none",
}


def _clock(v: str) -> str:
    """'23:00' -> '11 PM', '07:30' -> '7:30 AM'."""
    try:
        h, m = (int(x) for x in v.strip().split(":")[:2])
    except ValueError:
        return v
    mins = f":{m:02d}" if m else ""
    return f"{h % 12 or 12}{mins} {'AM' if h < 12 else 'PM'}"


def describe_policies(p: dict[str, Any], no_five_hour: bool = False) -> list[tuple[str, str]]:
    """The policies as sentences a person reads (label, text); the raw values stay in the data."""

    def g(k: str) -> str:
        return str(p.get(k, POLICY_DEFAULTS.get(k, ""))).strip()

    out: list[tuple[str, str]] = []
    lead, mem, mode = g("compaction_lead"), g("compaction_members"), g("compaction_mode")
    if mode == "off" or lead == "off" and mem == "off":
        out.append(("Compaction", "Never compacts on its own"))
    else:
        out.append(
            (
                "Compaction",
                f"Compacts at {lead}% of context"
                if lead == mem
                else f"Lead compacts at {lead}% of context, members at {mem}%",
            )
        )
        out.append(
            (
                "On compaction",
                {
                    "checkpoint": "Checkpoint, then compact",
                    "rotate": "Checkpoint, then start fresh",
                }.get(mode, mode.replace("_", " ").capitalize()),
            )
        )
    u = g("usage_monitor")
    out.append(
        (
            "Usage",
            "No usage pause"
            if u in ("", "off")
            else f"Pauses at {u}% of the 5-hour limit, resumes after reset"
            + (
                ". Claude does not report the 5-hour limit for this account now, so this pause cannot happen: Claude's own "
                "limit message stops the team"
                if no_five_hour
                else ""
            ),
        )
    )
    w = g("weekly_guard")
    out.append(
        ("Weekly limit", "No weekly guard" if w in ("", "off") else "Pauses near the weekly limit")
    )
    out.append(
        (
            "Permissions",
            {
                "auto": "Auto mode (Claude decides what needs a check)",
                "bypass_gate": "Bypass with the safety gate",
                "accept_edits": "Edits accepted, commands asked",
                "default": "Asks before acting",
            }.get(g("permission"), g("permission").replace("_", " ").capitalize()),
        )
    )
    d = g("desktop")
    out.append(
        (
            "Desktop",
            "Desktop control: off"
            if d in ("", "denied", "off")
            else "Desktop control: "
            + {"lead": "lead only", "lead_managers": "lead + managers"}.get(d, d),
        )
    )
    b = g("max_busy")
    out.append(
        (
            "Parallel work",
            "Every member may work at once"
            if b in ("", "all")
            else f"At most {b} members work at once",
        )
    )
    r = g("reports_to")
    out.append(("Reports", f"Reports to {r[:1].upper()}{r[1:]}" if r else "No report recipient"))
    q = g("quiet_hours")
    if "-" in q and q != "none":
        a, _, z = q.partition("-")
        out.append(("Quiet hours", f"Quiet {_clock(a)}\u2013{_clock(z)}"))
    else:
        out.append(("Quiet hours", "No quiet hours"))
    h = g("hard_stop")
    out.append(("Hard stop", "No hard stop" if h in ("", "none") else f"Hard stop at {h}"))
    return out


ALLOWED_FILES = (
    "png",
    "jpg",
    "gif",
    "webp",
    "pdf",
    "txt",
    "md",
    "csv",
    "docx",
    "xlsx",
    "pptx",
    "zip",
)
TEAM_QUOTA_MB = 50


class TeamsError(ValueError):
    """A user-facing validation problem (shown in the UI, nothing changed)."""


class Busy(TeamsError):
    """Another action on the team is still in progress (HTTP 409)."""


class NotFound(TeamsError):
    """The named team, task or directive does not exist."""


def _now() -> datetime:
    return datetime.now(UTC)


def iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds").replace("+00:00", "Z")


def ago(hours: float) -> str:
    if hours < 1:
        return f"{max(1, int(hours * 60))} min"
    if hours < 48:
        return f"{int(hours)} h"
    return f"{int(hours // 24)} d"


def hours_since(v: Any) -> float:
    from hub.console.timefmt import _parse

    d = _parse(v)
    return max(0.0, (datetime.now(UTC) - d).total_seconds() / 3600) if d else 0.0


def task_view(
    t: dict[str, Any], events: list[dict[str, Any]], directive: dict[str, Any] | None
) -> dict[str, Any]:
    """The task popup (TASK-195): only what is known. `events` = [{at, to, note}] stage changes oldest first. The title, stage, assignee
    and priority are the header; the timeline never repeats them."""
    started = next((e["at"] for e in events if e.get("to") == "working"), None) or t.get(
        "claimed_at"
    )
    last = events[-1] if events else None
    notes = [e for e in events if e.get("note")]
    rows = [("Created", t.get("created_at")), ("Started", started)]
    if last and last["at"] != started:
        rows.append(("Last change", last["at"]))
    if t["stage"] == "complete":
        rows.append(("Completed", t.get("updated_at")))
    return {
        "id": t["id"], "team_id": t.get("team_id"), "title": t["title"], "stage": t["stage"], "assignee": t.get("assignee"),
        "priority": t.get("priority") if t.get("priority") not in (None, "", "normal") else None,
        "details": (t.get("details") or "").strip(), "directive": directive, "due_at": t.get("due_at"),
        "note": notes[-1]["note"] if notes else None, "blocker": t.get("blocker"), "parked": t.get("parked"),
        "timeline": [{"label": k, "at": v, "rel": ago(hours_since(v)) + " ago"} for k, v in rows if v],
    }  # fmt: skip


class Bus:
    """In-process fan-out for live UI updates (SSE). Events are small: {kind, team?, id?}; the page refetches the region."""

    def __init__(self) -> None:
        self.subs: set[asyncio.Queue[dict[str, Any]]] = set()

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(200)
        self.subs.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        self.subs.discard(q)

    def publish(self, **ev: Any) -> None:
        for q in list(self.subs):
            try:
                q.put_nowait(ev)
            except asyncio.QueueFull:
                # a slow reader: drop its backlog and tell it to refetch everything (it stays subscribed)
                while not q.empty():
                    q.get_nowait()
                q.put_nowait({"kind": "resync"})


class TeamsSource:
    """The interface the console uses. Methods are async so a database-backed source drops in.

    The base class answers "nothing": a hub without a teams service shows the classic pages."""

    available = True
    fixtures = False
    writable = False  # True where create/move/post work (fixtures, the real service)

    def __init__(self) -> None:
        self.bus = Bus()

    async def run_events(self, run_id: str) -> Any:
        return None

    async def hosts(self) -> list[dict[str, Any]]:
        """Where a team can run: id, label and whether the hub knows the host is reachable."""
        return [
            {
                "id": h,
                "label": label,
                "online": h == "mini",
                "state": "" if h == "mini" else "not checked",
            }
            for h, label in HOSTS
        ]

    async def save_file(self, tid: str, name: str, data: bytes) -> dict[str, Any]:
        raise TeamsError("the teams service is not available")

    async def open_file(self, tid: str, fid: str) -> tuple[dict[str, Any], Any] | None:
        return None

    async def teams(self) -> list[dict[str, Any]]:
        return []

    async def team(self, tid: str) -> dict[str, Any] | None:
        return None

    async def everyone_extra(self) -> dict[str, Any]:
        return {}

    async def directives(self, **f: Any) -> list[dict[str, Any]]:
        return []

    async def directive(self, did: str) -> dict[str, Any] | None:
        return None

    async def needs_you(self) -> list[dict[str, Any]]:
        return []

    async def tasks(self, tid: str) -> list[dict[str, Any]]:
        return []

    async def task(self, task_id: str) -> dict[str, Any] | None:
        return None

    async def stats(self, tid: str) -> dict[str, Any]:
        return {}

    async def messages(self, tid: str) -> list[dict[str, Any]]:
        return []

    async def files(self, tid: str) -> dict[str, Any]:
        return {"files": [], "links": [], "used_mb": 0, "quota_mb": TEAM_QUOTA_MB}

    async def assignable(self) -> dict[str, Any]:
        return {"agents": [], "teams": []}

    # writes: a source that cannot write says so (the routes answer 503 before they get here)
    async def move_task(
        self,
        task_id: str,
        stage: str,
        on_kind: str = "",
        on_id: str = "",
        reason: str = "",
        team_id: str = "",
    ) -> dict[str, Any]:
        raise TeamsError("the teams service is not available")

    async def add_task(self, team_id: str, title: str, assignee: str = "") -> dict[str, Any]:
        raise TeamsError("the teams service is not available")

    async def create_directive(
        self, *, scope: str, title: str, done: str, due: str, details: str, assignees: list[str],
        past_ok: bool = False, file_ids: list[str] | None = None,
    ) -> dict[str, Any]:  # fmt: skip
        raise TeamsError("the teams service is not available")

    async def upload_directive_file(self, name: str, data: bytes) -> dict[str, Any]:
        raise TeamsError("the teams service is not available")

    async def directive_file(self, did: str, file_id: str) -> tuple[dict[str, Any], Any]:
        raise TeamsError("the teams service is not available")

    async def directive_action(self, did: str, action: str, form: dict[str, str]) -> None:
        raise TeamsError("the teams service is not available")

    async def post_message(self, tid: str, text: str, attachments: list[str] | None = None) -> None:
        raise TeamsError("the teams service is not available")

    async def set_team_status(self, tid: str, action: str) -> dict[str, Any]:
        raise TeamsError("the teams service is not available")

    async def set_focus(self, tid: str, focus: str) -> None:
        raise TeamsError("the teams service is not available")

    async def create_team(self, spec: dict[str, Any]) -> dict[str, Any]:
        raise TeamsError("the teams service is not available")


class EmptyTeams(TeamsSource):
    available = False


def _m(
    aid: str,
    name: str,
    title: str,
    key: str,
    parent: str | None,
    model: str,
    status: str,
    ctx: int,
    work: str | None,
    last_h: float,
    effort: str = "high",
) -> dict[str, Any]:
    return {
        "agent_id": aid,
        "name": name,
        "role_title": title,
        "role_key": key,
        "parent_agent_id": parent,
        "model": model,
        "effort": effort,
        "status": status,
        "ctx_pct": ctx,
        "working_on": work,
        "last_active_h": last_h,
    }


def _seed() -> dict[str, Any]:
    now = _now()
    teams = [
        {
            "id": "kg2",
            "name": "Knowledge Graph 2.0",
            "color": "green",
            "purpose": "Make the Brain's graph a living map of Ayman's notes.",
            "focus": "Hierarchy view and librarian structure pass",
            "kind": "claude_code",
            "host": "mini",
            "home_dir": "~/dev/agent-infra",
            "status": "running",
            "lead_agent_id": "kg2-lead-1",
            "room_id": "room-kg2",
            "policies": dict(POLICY_DEFAULTS),
            "members": [
                _m(
                    "kg2-lead-1",
                    "Chief of staff",
                    "Lead",
                    "lead",
                    None,
                    "opus",
                    "busy",
                    41,
                    "Reviewing the hub-detection PR",
                    0.1,
                ),
                _m(
                    "kg2-mgr-1",
                    "Graph manager",
                    "Manager",
                    "manager",
                    "kg2-lead-1",
                    "opus",
                    "idle",
                    22,
                    None,
                    1.5,
                ),
                _m(
                    "kg2-eng-1",
                    "Renderer engineer",
                    "Engineer",
                    "engineer",
                    "kg2-mgr-1",
                    "sonnet",
                    "busy",
                    63,
                    "Space+drag pan polish",
                    0.05,
                ),
                _m(
                    "kg2-eng-2",
                    "Indexer engineer",
                    "Engineer",
                    "engineer",
                    "kg2-mgr-1",
                    "sonnet",
                    "compacting",
                    79,
                    "Checkpointing before compaction",
                    0.3,
                ),
                _m(
                    "kg2-rev-1",
                    "Reviewer",
                    "Reviewer",
                    "reviewer",
                    "kg2-lead-1",
                    "sonnet",
                    "offline",
                    0,
                    None,
                    30,
                ),
            ],
        },
        {
            "id": "jarvis",
            "name": "Jarvis Voice",
            "color": "blue",
            "purpose": "Voice concierge and orchestrator for Ayman.",
            "focus": "Playbooks and latency",
            "kind": "claude_code",
            "host": "mini",
            "home_dir": "~/dev/jarvis",
            "status": "running",
            "lead_agent_id": "jarvis-lead-1",
            "room_id": "room-jarvis",
            "policies": dict(POLICY_DEFAULTS),
            "members": [
                _m(
                    "jarvis-lead-1",
                    "Orchestrator",
                    "Lead",
                    "lead",
                    None,
                    "sonnet",
                    "idle",
                    35,
                    None,
                    0.6,
                ),
                _m(
                    "jarvis-eng-1",
                    "Voice engineer",
                    "Engineer",
                    "engineer",
                    "jarvis-lead-1",
                    "sonnet",
                    "busy",
                    52,
                    "Barge-in latency",
                    0.1,
                ),
            ],
        },
        {
            "id": "platform",
            "name": "Agent Hub Platform",
            "color": "violet",
            "purpose": "The hub itself: rooms, tasks, teams.",
            "focus": "Teams data model",
            "kind": "claude_code",
            "host": "mini",
            "home_dir": "~/dev/agent-infra",
            "status": "paused",
            "lead_agent_id": "plat-lead-1",
            "room_id": "room-platform",
            "policies": dict(POLICY_DEFAULTS),
            "members": [
                _m(
                    "plat-lead-1",
                    "Platform lead",
                    "Lead",
                    "lead",
                    None,
                    "opus",
                    "idle",
                    55,
                    None,
                    5,
                ),
                _m(
                    "plat-eng-1",
                    "Backend engineer",
                    "Engineer",
                    "engineer",
                    "plat-lead-1",
                    "sonnet",
                    "idle",
                    30,
                    None,
                    5,
                ),
                _m(
                    "plat-eng-2",
                    "Provisioning engineer",
                    "Engineer",
                    "engineer",
                    "plat-lead-1",
                    "sonnet",
                    "idle",
                    12,
                    None,
                    6,
                ),
            ],
        },
        {
            "id": "research",
            "name": "Research Desk",
            "color": "amber",
            "purpose": "Market and technical research on request.",
            "focus": "No focus set this week.",
            "kind": "claude_code",
            "host": "macbook",
            "home_dir": "~/dev/research",
            "status": "failed",
            "lead_agent_id": "res-lead-1",
            "room_id": "room-research",
            "policies": dict(POLICY_DEFAULTS),
            "members": [
                _m(
                    "res-lead-1",
                    "Researcher",
                    "Lead",
                    "lead",
                    None,
                    "sonnet",
                    "offline",
                    0,
                    None,
                    80,
                )
            ],
        },
    ]
    due = lambda d: iso(now + timedelta(days=d))  # noqa: E731
    directives = [
        {
            "id": "d1",
            "title": "Ship the hierarchical Brain view to production",
            "definition_of_done": "Live on the Mini, prod graph shows ROOT > domain > subdomain, Ayman has used it for a day.",
            "details": "Background: TASK-131..138. Verify on the real brain, not only fixtures.",
            "team_id": "kg2",
            "assignees": [{"kind": "team", "id": "kg2"}],
            "rank": 1,
            "due_at": due(-3),
            "status": "active",
            "done": 3,
            "total": 5,
            "files": [{"name": "brain-structure.md", "size": 8200}],
            "history": [("2026-11-21", "Created by ayman"), ("2026-11-23", "Rank set to #1")],
            "created_by": "ayman",
        },
        {
            "id": "d2",
            "title": "Playbooks for Notes, Messages and Edge",
            "definition_of_done": "Jarvis opens each app, does the 3 common actions and verifies it, without asking.",
            "details": "",
            "team_id": "jarvis",
            "assignees": [{"kind": "agent", "id": "jarvis-eng-1"}],
            "rank": 2,
            "due_at": due(2),
            "status": "active",
            "done": 1,
            "total": 3,
            "files": [],
            "history": [("2026-11-23", "Created by ayman")],
            "created_by": "ayman",
        },
        {
            "id": "d3",
            "title": "Teams data model and API contract",
            "definition_of_done": "Migrations 017+, REST + MCP tools, contract doc published.",
            "details": "",
            "team_id": "platform",
            "assignees": [{"kind": "team", "id": "platform"}],
            "rank": 1,
            "due_at": due(-1),
            "status": "active",
            "done": 2,
            "total": 6,
            "files": [],
            "history": [],
            "created_by": "ayman",
        },
        {
            "id": "d4",
            "title": "Weekly market scan: AI agent consoles",
            "definition_of_done": "A one-page summary in the Brain.",
            "details": "",
            "team_id": "research",
            "assignees": [{"kind": "agent", "id": "res-lead-1"}],
            "rank": 3,
            "due_at": due(6),
            "status": "active",
            "done": 0,
            "total": 1,
            "files": [],
            "history": [],
            "created_by": "ayman",
        },
        {
            "id": "d5",
            "title": "Fix the 3D label glitching",
            "definition_of_done": "0% stale frames on the real GPU.",
            "details": "",
            "team_id": "kg2",
            "assignees": [{"kind": "agent", "id": "kg2-eng-1"}],
            "rank": 1,
            "due_at": due(-10),
            "status": "completed",
            "done": 2,
            "total": 2,
            "files": [],
            "history": [("2026-11-22", "Completed")],
            "created_by": "ayman",
        },
    ]

    def task(
        tid: str,
        team: str,
        title: str,
        stage: str,
        who: str | None,
        age_h: float,
        directive: str | None = None,
        blocker: dict[str, Any] | None = None,
        pri: str = "normal",
    ) -> dict[str, Any]:
        return {
            "id": tid,
            "team_id": team,
            "title": title,
            "stage": stage,
            "assignee": who,
            "age_h": age_h,
            "directive_id": directive,
            "blocker": blocker,
            "priority": pri,
        }

    tasks = [
        task("t1", "kg2", "Label fader hysteresis tuning", "in_progress", "kg2-eng-1", 3, "d1"),
        task("t2", "kg2", "Hub detection from PART_OF chain", "review", "kg2-eng-2", 26, "d1"),
        task("t3", "kg2", "Prod graph snapshot regression test", "backlog", None, 5, "d1"),
        task(
            "t4",
            "kg2",
            "Real-GPU pan check",
            "blocked",
            "kg2-eng-1",
            40,
            "d1",
            {
                "on_kind": "owner",
                "on_id": "ayman",
                "reason": "Needs Ayman to approve a headed Chrome run on the Mini",
            },
        ),
        task(
            "t5",
            "kg2",
            "Reaction-aware librarian notes",
            "blocked",
            "kg2-eng-2",
            8,
            "d1",
            {
                "on_kind": "agent",
                "on_id": "plat-eng-1",
                "reason": "Waiting for the teams API contract",
            },
        ),
        task("t6", "kg2", "Cluster label overlap", "complete", "kg2-eng-1", 70, "d5"),
        task("t7", "kg2", "Opaque node materials", "complete", "kg2-eng-1", 90, "d5"),
        task("t8", "jarvis", "Notes playbook", "complete", "jarvis-eng-1", 20, "d2"),
        task("t9", "jarvis", "Messages playbook", "in_progress", "jarvis-eng-1", 2, "d2"),
        task("t10", "jarvis", "Edge + Canvas playbook", "backlog", None, 2, "d2"),
        task("t11", "platform", "Migration 017 teams", "review", "plat-eng-1", 30, "d3"),
        task("t12", "platform", "Provision-run model", "in_progress", "plat-eng-2", 12, "d3"),
        task("t13", "platform", "MCP tools: list_teams, my_role", "backlog", None, 6, "d3"),
        task("t14", "research", "Collect 5 console products", "backlog", None, 50, "d4"),
    ]
    messages = {
        "kg2": [
            {
                "from": "kg2-lead-1",
                "text": "Pipeline is set up. Engineers: pick from Backlog.",
                "at_h": 5,
            },
            {
                "from": "kg2-eng-1",
                "text": "Starting the fader tuning now, will report in Review.",
                "at_h": 3.2,
            },
            {
                "from": "ayman",
                "text": "Use the real prod snapshot for the regression test.",
                "at_h": 1.1,
            },
        ],
    }
    files = {
        "kg2": [
            {"name": "brain-structure.md", "size": 8200},
            {"name": "prod-shape.png", "size": 412_000},
        ]
    }
    links = {
        "kg2": [{"label": "docs/brain-structure.md", "url": "https://example.com/brain-structure"}]
    }
    series = {
        "kg2": [0, 0, 1, 0, 2, 1, 3, 1],
        "jarvis": [0, 1, 0, 1, 2, 0, 1, 1],
        "platform": [0, 0, 0, 1, 0, 0, 1, 0],
        "research": [0, 0, 0, 0, 0, 0, 0, 0],
    }
    return {
        "teams": teams,
        "directives": directives,
        "tasks": tasks,
        "messages": messages,
        "files": files,
        "links": links,
        "series": series,
        "extra_agents": [
            {"id": "ayman", "name": "Ayman Mohammed"},
            {"id": "duet", "name": "Duet"},
            {"id": "spectre", "name": "Spectre"},
        ],
    }


class FixtureTeams(TeamsSource):
    """In-memory teams. Mutations publish bus events like the real service would; state is per instance (one per app)."""

    fixtures = True
    writable = True

    def __init__(self) -> None:
        super().__init__()
        self.db = _seed()
        self.runs: dict[str, dict[str, Any]] = {}
        self._n = 100

    def _id(self, p: str) -> str:
        self._n += 1
        return f"{p}{self._n}"

    # ---- reads ------------------------------------------------------------------------------------
    def _decorate(self, t: dict[str, Any]) -> dict[str, Any]:
        t = copy.deepcopy(t)
        ms = t["members"]
        t["busy"] = sum(1 for m in ms if m["status"] == "busy")
        t["warn_ctx"] = any(m["ctx_pct"] >= 75 for m in ms)
        for m in ms:
            m["last_active"] = ago(m["last_active_h"]) + " ago"
        st = self._stats(t["id"])
        t["late"] = st["late"]
        t["health"] = "late" if st["late"] else "ok"
        t["stats"] = st
        return t

    async def teams(self) -> list[dict[str, Any]]:
        return [self._decorate(t) for t in self.db["teams"]]

    async def team(self, tid: str) -> dict[str, Any] | None:
        t = next((x for x in self.db["teams"] if x["id"] == tid), None)
        return self._decorate(t) if t else None

    def _stats(self, tid: str) -> dict[str, Any]:
        ds = [d for d in self.db["directives"] if d["team_id"] == tid]
        active = [d for d in ds if d["status"] == "active"]
        now = _now()
        late = sum(
            1
            for d in active
            if d["due_at"] and datetime.fromisoformat(d["due_at"].replace("Z", "+00:00")) < now
        )
        done = [d for d in ds if d["status"] == "completed"]
        total = len(ds)
        on_time = len(done) + max(0, len(active) - late)
        series = self.db["series"].get(tid, [0] * 8)
        tasks = [t for t in self.db["tasks"] if t["team_id"] == tid]
        cap_total = 3 * max(
            1,
            len(next((x for x in self.db["teams"] if x["id"] == tid), {"members": []})["members"]),
        )
        busy = sum(1 for t in tasks if t["stage"] in ("in_progress", "review"))
        return {
            "on_time": on_time,
            "on_time_of": max(total, on_time),
            "on_time_pct": round(100 * on_time / max(total, 1)),
            "finished_4w": sum(series[-4:]) + len([t for t in tasks if t["stage"] == "complete"]),
            "series": series,
            "avg_days": 3.9 if tid != "research" else 0.0,
            "avg_label": "3.9 d" if tid != "research" else "",
            "capacity_used": busy,
            "capacity_total": cap_total,
            "late": late,
            "active": len(active),
        }

    async def stats(self, tid: str) -> dict[str, Any]:
        return self._stats(tid)

    async def everyone_extra(self) -> dict[str, Any]:
        """team membership per agent id (for the Everyone filters)."""
        out: dict[str, str] = {}
        for t in self.db["teams"]:
            for m in t["members"]:
                out[m["agent_id"]] = t["id"]
        return {"team_of": out}

    async def directives(
        self, status: str = "active", team: str = "", agent: str = "", q: str = ""
    ) -> list[dict[str, Any]]:
        out = []
        now = _now()
        for d in self.db["directives"]:
            if status not in ("all", "") and d["status"] != status:
                continue
            if team and d["team_id"] != team:
                continue
            if (
                agent
                and not any(a["kind"] == "agent" and a["id"] == agent for a in d["assignees"])
                and not (
                    any(a["kind"] == "team" for a in d["assignees"])
                    and agent
                    in [
                        m["agent_id"]
                        for t in self.db["teams"]
                        if t["id"] == d["team_id"]
                        for m in t["members"]
                    ]
                )
            ):
                continue
            if q and q.lower() not in d["title"].lower():
                continue
            x = copy.deepcopy(d)
            due = (
                datetime.fromisoformat(d["due_at"].replace("Z", "+00:00")) if d["due_at"] else None
            )
            x["overdue_days"] = (
                (now - due).days + 1 if due and due < now and d["status"] == "active" else 0
            )
            x["due_in_days"] = (due - now).days + 1 if due and due >= now else None
            team_row = next((t for t in self.db["teams"] if t["id"] == d["team_id"]), None)
            x["team_name"], x["team_color"] = (
                (team_row["name"], team_row["color"]) if team_row else (None, "slate")
            )
            out.append(x)
        out.sort(key=lambda d: (d["rank"], d["due_at"] or "9"))
        return out

    async def directive(self, did: str) -> dict[str, Any] | None:
        rows = await self.directives(status="all")
        d = next((x for x in rows if x["id"] == did), None)
        if d:
            d["tasks"] = [t for t in self.db["tasks"] if t["directive_id"] == did]
        return d

    async def task(self, task_id: str) -> dict[str, Any] | None:
        t = next((x for x in self.db["tasks"] if x["id"] == task_id), None)
        if t is None:
            return None
        d = next((x for x in self.db["directives"] if x["id"] == t.get("directive_id")), None)
        at = (datetime.now(UTC) - timedelta(hours=t["age_h"])).isoformat()
        return task_view(
            {**t, "created_at": at, "updated_at": at, "details": t.get("details", "")},
            [],
            {"id": d["id"], "title": d["title"]} if d else None,
        )

    async def tasks(self, tid: str) -> list[dict[str, Any]]:
        out = []
        for t in self.db["tasks"]:
            if t["team_id"] == tid:
                x = copy.deepcopy(t)
                x["age"] = ago(t["age_h"])
                x["moves"] = list(MOVES[t["stage"]])
                out.append(x)
        return out

    async def messages(self, tid: str) -> list[dict[str, Any]]:
        return [{**m, "at": ago(m["at_h"]) + " ago"} for m in self.db["messages"].get(tid, [])]

    async def files(self, tid: str) -> dict[str, Any]:
        fs = self.db["files"].get(tid, [])
        return {
            "files": fs,
            "used_mb": round(sum(f["size"] for f in fs) / 1_048_576, 1),
            "quota_mb": TEAM_QUOTA_MB,
            "links": self.db["links"].get(tid, []),
        }

    async def needs_you(self) -> list[dict[str, Any]]:
        return [
            {
                "task_id": t["id"],
                "team_id": t["team_id"],
                "title": t["title"],
                "reason": t["blocker"]["reason"],
                "age": ago(t["age_h"]),
            }
            for t in self.db["tasks"]
            if t["stage"] == "blocked" and t["blocker"] and t["blocker"]["on_kind"] == "owner"
        ]

    async def assignable(self) -> dict[str, Any]:
        agents = [
            {
                "id": m["agent_id"],
                "name": m["name"],
                "queue": sum(
                    1
                    for t in self.db["tasks"]
                    if t["assignee"] == m["agent_id"]
                    and t["stage"] in ("backlog", "in_progress", "blocked", "review")
                ),
            }
            for t in self.db["teams"]
            for m in t["members"]
        ]
        from hub.console import (
            picker,
        )  # not at module level: picker -> agents -> ... -> this module

        queue = {a["id"]: a["queue"] for a in agents}
        rows = [
            {
                "id": m["agent_id"],
                "display_name": m["name"],
                "kind": "claude_code",
                "lifecycle": "permanent",
                "scopes": ["hub:tasks"],
                "queue": queue.get(m["agent_id"], 0),
            }
            for t in self.db["teams"]
            for m in t["members"]
        ]
        return {
            "agents": agents,
            "teams": [
                {"id": t["id"], "name": t["name"], "color": t["color"]} for t in self.db["teams"]
            ],
            **picker.build(
                rows,
                [
                    {
                        **t,
                        "lead_agent_id": next(
                            (m["agent_id"] for m in t["members"] if not m["parent_agent_id"]), None
                        ),
                    }
                    for t in self.db["teams"]
                ],
                [
                    {**m, "team_id": t["id"], "position": i}
                    for t in self.db["teams"]
                    for i, m in enumerate(t["members"])
                ],
            ),
        }

    # ---- writes -----------------------------------------------------------------------------------
    async def move_task(
        self,
        task_id: str,
        stage: str,
        on_kind: str = "",
        on_id: str = "",
        reason: str = "",
        team_id: str = "",
    ) -> dict[str, Any]:
        t = next((x for x in self.db["tasks"] if x["id"] == task_id), None)
        if t is None or (team_id and t["team_id"] != team_id):
            raise NotFound("no such task")
        if stage not in STAGES or stage not in MOVES[t["stage"]]:
            raise TeamsError(
                f"a task in {STAGE_LABEL[t['stage']]} cannot move to {STAGE_LABEL.get(stage, stage)}"
            )
        if stage == "blocked":
            if on_kind not in ("agent", "team", "owner") or not on_id or not reason.strip():
                raise TeamsError("blocked needs who it is blocked on and why")
            t["blocker"] = {"on_kind": on_kind, "on_id": on_id, "reason": reason.strip()[:300]}
        elif t["stage"] == "blocked":
            t["blocker"] = None
        t["stage"] = stage
        t["age_h"] = 0.0
        self.bus.publish(kind="task", team=t["team_id"], id=task_id)
        return t

    async def add_task(self, team_id: str, title: str, assignee: str = "") -> dict[str, Any]:
        title = " ".join((title or "").split())[:200]
        if not title:
            raise TeamsError("give the task a title")
        if not any(x["id"] == team_id for x in self.db["teams"]):
            raise TeamsError("no such team")
        t = {
            "id": self._id("t"),
            "team_id": team_id,
            "title": title,
            "stage": "backlog",
            "assignee": assignee or None,
            "age_h": 0.0,
            "directive_id": None,
            "blocker": None,
            "priority": "normal",
        }
        self.db["tasks"].append(t)
        self.bus.publish(kind="task", team=team_id, id=t["id"])
        return t

    async def create_directive(
        self, *, scope: str, title: str, done: str, due: str, details: str, assignees: list[str],
        past_ok: bool = False, file_ids: list[str] | None = None,
    ) -> dict[str, Any]:  # fmt: skip
        title = " ".join((title or "").split())[:200]
        missing = []
        if not title:
            missing.append("a title")
        if not (done or "").strip():
            missing.append("a definition of done")
        if not assignees:
            missing.append("someone to assign it to")
        if missing:
            raise TeamsError("Still needed: " + ", ".join(missing))
        team_id = None
        asg = []
        for a in assignees:
            if scope == "team":
                if not any(t["id"] == a for t in self.db["teams"]):
                    raise TeamsError("unknown team")
                asg.append({"kind": "team", "id": a})
                team_id = a
            else:
                asg.append({"kind": "agent", "id": a})
                team_id = team_id or next(
                    (
                        t["id"]
                        for t in self.db["teams"]
                        if any(m["agent_id"] == a for m in t["members"])
                    ),
                    None,
                )
        due_at = None
        if due:
            try:
                due_at = iso(datetime.fromisoformat(due).replace(tzinfo=UTC))
            except ValueError:
                raise TeamsError("deadline must be a date") from None
        d = {
            "id": self._id("d"),
            "title": title,
            "definition_of_done": done.strip()[:4000],
            "details": (details or "").strip()[:8000],
            "team_id": team_id,
            "assignees": asg,
            "rank": 1 + len([x for x in self.db["directives"] if x["status"] == "active"]),
            "due_at": due_at,
            "status": "active",
            "done": 0,
            "total": 1,
            "files": [],
            "history": [(_now().date().isoformat(), "Created by ayman")],
            "created_by": "ayman",
        }
        self.db["directives"].append(d)
        self.bus.publish(kind="directive", team=team_id, id=d["id"])
        return d

    async def post_message(self, tid: str, text: str, attachments: list[str] | None = None) -> None:
        text = (text or "").strip()
        if not text:
            raise TeamsError("write something first")
        self.db["messages"].setdefault(tid, []).append(
            {"from": "ayman", "text": text[:4000], "at_h": 0.0}
        )
        self.bus.publish(kind="discussion", team=tid)

    async def set_team_status(self, tid: str, action: str) -> dict[str, Any]:
        t = next((x for x in self.db["teams"] if x["id"] == tid), None)
        if t is None:
            raise TeamsError("no such team")
        to = {"start": "running", "pause": "paused", "resume": "running", "stop": "stopped"}.get(
            action
        )
        if not to:
            raise TeamsError("unknown action")
        t["status"] = to
        for m in t["members"]:
            m["status"] = (
                "idle" if to == "running" else "offline" if to == "stopped" else m["status"]
            )
        self.bus.publish(kind="team", team=tid)
        return t

    def validate_team(self, spec: dict[str, Any]) -> list[str]:
        """Step-by-step validation of the wizard payload: returns the list of problems (empty = ok)."""
        bad = []
        slug = spec.get("slug", "")
        if not SLUG.fullmatch(slug):
            bad.append("name: 2-31 letters, digits or dashes, starting with a letter")
        elif any(t["id"] == slug for t in self.db["teams"]):
            bad.append(f"name: a team '{slug}' already exists")
        if spec.get("color") not in COLORS:
            bad.append("color: pick one of the colors")
        if spec.get("host") not in [h for h, _ in HOSTS]:
            bad.append("host: pick the Mac mini or the MacBook")
        home = spec.get("home_dir", "")
        if not re.fullmatch(r"(~|/Users/[^/]+)/[A-Za-z0-9._/-]{1,120}", home) or ".." in home:
            bad.append("directory: a folder under ~/dev or ~/Jarvis")
        members = spec.get("members") or []
        if not members:
            bad.append("hierarchy: at least a lead")
        else:
            roots = [m for m in members if m.get("parent") in (None, "")]
            if len(roots) != 1:
                bad.append("hierarchy: exactly one lead at the top")
            if any(m.get("model") not in MODELS for m in members):
                bad.append("hierarchy: every member needs a model")
        return bad

    async def create_team(self, spec: dict[str, Any]) -> dict[str, Any]:
        bad = self.validate_team(spec)
        if bad:
            raise TeamsError("; ".join(bad))
        slug = spec["slug"]
        members = []
        idmap: dict[int, str] = {}
        for i, m in enumerate(spec["members"]):
            aid = f"{slug}-{m['role_key']}-{i + 1}"
            idmap[i] = aid
            members.append(
                _m(
                    aid,
                    m["role_title"],
                    m["role_title"],
                    m["role_key"],
                    None,
                    m["model"],
                    "offline",
                    0,
                    None,
                    0,
                    m.get("effort", "high"),
                )
            )
        for i, m in enumerate(spec["members"]):
            p = m.get("parent")
            members[i]["parent_agent_id"] = idmap[int(p)] if p not in (None, "") else None
        team = {
            "id": slug,
            "name": spec.get("name") or slug,
            "color": spec["color"],
            "purpose": spec.get("purpose", ""),
            "focus": spec.get("focus", ""),
            "kind": "claude_code",
            "host": spec["host"],
            "home_dir": spec["home_dir"],
            "status": "provisioning",
            "lead_agent_id": members[0]["agent_id"],
            "room_id": f"room-{slug}",
            "policies": {
                **POLICY_DEFAULTS,
                **{k: v for k, v in (spec.get("policies") or {}).items() if k in POLICY_DEFAULTS},
            },
            "members": members,
        }
        self.db["teams"].append(team)
        steps = [
            "Validate",
            "Create identities",
            "Write charter files",
            "Set up grounding",
            "Launch sessions",
            "Kick off",
        ]
        run = {
            "id": self._id("run"),
            "team": slug,
            "steps": [{"step": s, "state": "pending", "detail": ""} for s in steps],
            "i": 0,
            "failed": False,
        }
        self.runs[run["id"]] = run
        self.bus.publish(kind="team", team=slug)
        return run

    async def save_file(self, tid: str, name: str, data: bytes) -> dict[str, Any]:
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        if ext not in ALLOWED_FILES:
            raise TeamsError("that file type is not allowed")
        if len(data) > 10 * 1024 * 1024:
            raise TeamsError("a file can be at most 10 MB")
        if not data:
            raise TeamsError("that file is empty")
        row = {"id": self._id("f"), "name": name.replace("/", "_")[:120], "size": len(data)}
        self.db["files"].setdefault(tid, []).append(row)
        self.bus.publish(kind="team", team=tid)
        return row

    async def run_events(self, run_id: str) -> Any:
        if self.run(run_id) is None:
            return None

        async def gen() -> Any:
            while True:
                run = self.advance_run(run_id)
                yield run
                if run is None or run["i"] >= len(run["steps"]):
                    return
                await asyncio.sleep(0.7)

        return gen()

    def advance_run(self, run_id: str) -> dict[str, Any] | None:
        """Fixture stand-in for the provisioning engine: each call completes one step (the UI polls the progress stream)."""
        run = self.runs.get(run_id)
        if run is None:
            return None
        i = run["i"]
        if i < len(run["steps"]):
            s = run["steps"][i]
            s["state"], s["detail"] = "done", "ok"
            run["i"] += 1
            if run["i"] < len(run["steps"]):
                run["steps"][run["i"]]["state"] = "running"
        if run["i"] >= len(run["steps"]):
            t = next((x for x in self.db["teams"] if x["id"] == run["team"]), None)
            if t:
                t["status"] = "running"
                for m in t["members"]:
                    m["status"] = "idle"
            self.bus.publish(kind="team", team=run["team"])
        return run

    def run(self, run_id: str) -> dict[str, Any] | None:
        return self.runs.get(run_id)
