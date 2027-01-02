"""The team spec the host side acts on (docs/80-agent-teams.md §2, §4, §5), and its validation.

The hub stores teams; this package turns a spec into running tmux sessions. The spec arrives as JSON (pulled from the hub by run
id, never typed by an operator on the host), so everything here is validated as untrusted input: slugs and ids are
charset-checked before they reach a path, a shell command or a tmux target, and `home_dir` must sit under an allowed root.
"""

from __future__ import annotations

import os
import re
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hub_teams import accounts

SLUG_RE = re.compile(r"^[a-z][a-z0-9-]{1,38}[a-z0-9]$")
AGENT_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
ROLE_KEYS = ("lead", "manager", "engineer", "reviewer", "researcher", "custom")
MODELS = ("fable", "opus", "sonnet", "haiku")
EXPLICIT_MODEL_RE = re.compile(r"^claude-[a-z0-9.\-\[\]]{2,60}$")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
PERMISSION_MODES = (
    "auto",
    "default",
    "acceptEdits",
    "bypassPermissions",
)  # the claude CLI names; `auto` = Claude decides what needs a check
UUID_NS = uuid.UUID(
    "5b0a1c7e-6f5e-4c63-9a52-0f0d6d6f6a11"
)  # fixed namespace: session ids are derived, so a retry reuses them

LEAD_SCOPES = ("hub:read", "hub:send", "hub:rooms", "hub:tasks", "hub:directives")
WORKER_SCOPES = ("hub:read", "hub:send", "hub:tasks")


class SpecError(ValueError):
    """The spec is not acceptable. The message names the field; it is shown on the failed provision step."""


@dataclass(frozen=True)
class Policies:
    """§5 with the documented defaults. Percentages are of the context window (compaction) or the 5-hour window (usage)."""

    compaction_lead: str = "pct"  # off | pct | boundary
    compaction_lead_pct: int = 55
    compaction_members: str = "pct"  # off | pct | lead
    compaction_members_pct: int = 55
    compaction_mode: str = "compact"  # compact | rotate
    usage_monitor: bool = True
    usage_pct: int = 95
    weekly_guard_pct: int = 0  # 0 = off
    permission_mode: str = "bypassPermissions"
    desktop_roles: tuple[
        str, ...
    ] = ()  # agent ids (or role keys) allowed desktop control; empty = denied for all
    no_subagents: bool = False  # TASK-248: the Agent tool is denied to every member
    max_busy: int = 0  # 0 = all
    quiet_hours: str = "23:00-07:00"
    hard_stop: str = ""  # "" = none, else ISO local time
    claude_account: str = accounts.MAIN  # TEAM-ACCOUNT: which Claude account the team runs on

    @staticmethod
    def from_dict(d: dict[str, Any] | None) -> Policies:
        d = dict(d or {})
        p = Policies(
            compaction_lead=str(d.get("compaction_lead", "pct")),
            compaction_lead_pct=int(d.get("compaction_lead_pct", 55)),
            compaction_members=str(d.get("compaction_members", "pct")),
            compaction_members_pct=int(d.get("compaction_members_pct", 55)),
            compaction_mode=str(d.get("compaction_mode", "compact")),
            usage_monitor=bool(d.get("usage_monitor", True)),
            usage_pct=int(d.get("usage_pct", 95)),
            weekly_guard_pct=int(d.get("weekly_guard_pct", 0)),
            permission_mode=str(d.get("permission_mode", "bypassPermissions")),
            desktop_roles=tuple(str(x) for x in d.get("desktop_roles", ())),
            no_subagents=d.get("no_subagents") is True,
            max_busy=int(d.get("max_busy", 0)),
            quiet_hours=str(d.get("quiet_hours", "23:00-07:00")),
            hard_stop=str(d.get("hard_stop", "")),
            claude_account=str(d.get("claude_account") or accounts.MAIN),
        )
        p.validate()
        return p

    def validate(self) -> None:
        if not accounts.LABEL.fullmatch(self.claude_account):
            raise SpecError("policies.claude_account is not an account label")
        if self.compaction_lead not in ("off", "pct", "boundary"):
            raise SpecError("policies.compaction_lead must be off, pct or boundary")
        if self.compaction_members not in ("off", "pct", "lead"):
            raise SpecError("policies.compaction_members must be off, pct or lead")
        for name, v in (
            ("compaction_lead_pct", self.compaction_lead_pct),
            ("compaction_members_pct", self.compaction_members_pct),
        ):
            if not 40 <= v <= 80:
                raise SpecError(f"policies.{name} must be 40-80")
        if self.compaction_mode not in ("compact", "rotate"):
            raise SpecError("policies.compaction_mode must be compact or rotate")
        if not 90 <= self.usage_pct <= 99:
            raise SpecError("policies.usage_pct must be 90-99")
        if not 0 <= self.weekly_guard_pct <= 100:
            raise SpecError("policies.weekly_guard_pct must be 0-100")
        if self.permission_mode not in PERMISSION_MODES:
            raise SpecError(
                "policies.permission_mode must be auto, default, acceptEdits or bypassPermissions"
            )
        if not 0 <= self.max_busy <= 8:
            raise SpecError("policies.max_busy must be 0-8")
        if not re.fullmatch(r"\d\d:\d\d-\d\d:\d\d", self.quiet_hours):
            raise SpecError("policies.quiet_hours must look like 23:00-07:00")


@dataclass(frozen=True)
class Member:
    agent_id: str
    role_title: str
    role_key: str
    parent: str | None  # agent id of the parent; None only for the lead (the single root)
    model: str
    effort: str = ""
    position: int = 0
    session_id: str = ""  # fixed uuid; derived from team+agent when the hub did not set one
    window: str = ""  # tmux window name (the role key + position); derived (adopted teams: the existing window's name)
    existing: bool = False  # adopted teams: the hub identity already exists (never created, rotated or revoked by the host)
    no_subagents: bool | None = (
        None  # what the hub's rules say for this member; None (an older hub) = the team policy
    )
    managed: bool = (
        False  # adopted teams: added from the console, so the host starts, stops and revokes it
    )
    remote_control: bool | None = (
        None  # start with Claude Code Remote Control; None = on for a team's lead only
    )

    brain: bool = False  # the hub says this identity may read the Brain (brain:read): it is given the local Brain server

    @property
    def is_lead(self) -> bool:
        return self.parent is None


@dataclass(frozen=True)
class TeamSpec:
    run_id: str
    slug: str
    name: str
    purpose: str
    focus: str
    host: str
    home_dir: Path
    members: tuple[Member, ...]
    policies: Policies = field(default_factory=Policies)
    directives: tuple[
        dict[str, Any], ...
    ] = ()  # active directives shown in the kickoff (titles, done-when, due)
    allow_desktop: bool = False
    mode: str = "managed"  # "adopted": the team already runs in `session`; the host observes it and never launches/kills/types (TASK-173)
    session: str = ""  # adopted: the existing tmux session name

    @property
    def adopted(self) -> bool:
        return self.mode == "adopted"

    def observed(self, m: Member) -> bool:
        """Is this member one the host only watches (an adopted team's own), never starting, stopping or revoking it?"""
        return self.adopted and not m.managed

    @property
    def lead(self) -> Member:
        return next(m for m in self.members if m.parent is None)

    @property
    def tmux_session(self) -> str:
        return self.session or f"team-{self.slug}"

    @property
    def team_dir(self) -> Path:
        return self.home_dir / ".agent-team"

    def member(self, agent_id: str) -> Member:
        return next(m for m in self.members if m.agent_id == agent_id)

    def children(self, agent_id: str) -> list[Member]:
        return [m for m in self.members if m.parent == agent_id]

    def depth(self, agent_id: str) -> int:
        n, cur = 0, self.member(agent_id)
        while cur.parent is not None:
            cur = self.member(cur.parent)
            n += 1
        return n


def _text(d: dict[str, Any], key: str, cap: int, required: bool = False) -> str:
    v = d.get(key, "")
    if v is None:
        v = ""
    if not isinstance(v, str):
        raise SpecError(f"{key} must be text")
    v = v.strip()
    if required and not v:
        raise SpecError(f"{key} is required")
    if len(v) > cap:
        raise SpecError(f"{key} is longer than {cap} characters")
    if "\x00" in v:
        raise SpecError(f"{key} has a NUL byte")
    return v


def valid_model(m: str) -> bool:
    return m in MODELS or bool(EXPLICIT_MODEL_RE.fullmatch(m))


def session_uuid(slug: str, agent_id: str) -> str:
    return str(uuid.uuid5(UUID_NS, f"{slug}/{agent_id}"))


def allowed_roots(extra: tuple[Path, ...] = ()) -> tuple[Path, ...]:
    home = Path.home()
    return (home / "dev", home / "Jarvis", *extra)


def check_home_dir(raw: str, roots: tuple[Path, ...]) -> Path:
    """§4.1: under ~/dev, ~/Jarvis or a configured root (created later when new). Symlinks are resolved first, so a link out of
    an allowed root does not pass; a root itself is not allowed (a team never takes over ~/dev)."""
    if not isinstance(raw, str) or not raw.startswith("/") or "\x00" in raw:
        raise SpecError("home_dir must be an absolute path")
    p = Path(raw)
    if (
        ".." in p.parts
    ):  # never trust a path that climbs: the non-existent tail is joined textually below
        raise SpecError("home_dir must not contain '..'")
    p = Path(os.path.normpath(raw))
    probe = p
    while (
        not probe.exists() and probe != probe.parent
    ):  # resolve the deepest existing ancestor (the dir may be new)
        probe = probe.parent
    real = Path(os.path.normpath(probe.resolve() / p.relative_to(probe)))
    for root in roots:
        r = root.resolve()
        if real != r and r in real.parents:
            return real
    raise SpecError(f"home_dir must be inside one of: {', '.join(str(r) for r in roots)}")


def parse_spec(
    d: dict[str, Any], roots: tuple[Path, ...] | None = None, desktop_roles_ok: bool = True
) -> TeamSpec:
    """Validate and normalise a spec dict (the §4.1 validate step). Raises SpecError naming the first problem."""
    if not isinstance(d, dict):
        raise SpecError("spec must be an object")
    run_id = _text(d, "run_id", 64, True)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", run_id):
        raise SpecError("run_id has characters outside A-Z a-z 0-9 _ -")
    slug = _text(d, "slug", 40, True)
    if not SLUG_RE.fullmatch(slug):
        raise SpecError(
            "slug must be 3-40 chars: lowercase letters, digits, hyphens, starting with a letter"
        )
    mode = str(d.get("mode") or "managed")
    if mode not in ("managed", "adopted"):
        raise SpecError("mode must be managed or adopted")
    session = _text(d, "tmux_session", 60)
    if mode == "adopted" and not re.fullmatch(r"[A-Za-z0-9_-]{1,60}", session):
        raise SpecError("an adopted team needs the existing tmux_session")
    if mode != "adopted":
        session = ""
    if str(d.get("kind", "claude_code")) != "claude_code":
        raise SpecError("only kind claude_code runs on a host (cloud teams are not built yet)")
    home_dir = check_home_dir(
        str(d.get("home_dir", "")), roots if roots is not None else allowed_roots()
    )
    raw_members = d.get("members")
    if not isinstance(raw_members, list) or not raw_members:
        raise SpecError("members must be a non-empty list")
    if len(raw_members) > 24:
        raise SpecError("at most 24 members")
    members: list[Member] = []
    ids: set[str] = set()
    for i, m in enumerate(raw_members):
        if not isinstance(m, dict):
            raise SpecError(f"members[{i}] must be an object")
        aid = _text(m, "agent_id", 64, True)
        if not AGENT_RE.fullmatch(aid):
            raise SpecError(f"members[{i}].agent_id has characters outside a-z 0-9 . _ -")
        if aid in ids:
            raise SpecError(f"duplicate agent_id {aid}")
        ids.add(aid)
        role_key = _text(m, "role_key", 20) or "custom"
        if role_key not in ROLE_KEYS:
            raise SpecError(f"members[{i}].role_key must be one of {', '.join(ROLE_KEYS)}")
        model = _text(m, "model", 64, True)
        if not valid_model(model):
            raise SpecError(
                f"members[{i}].model {model!r} is not fable, opus, sonnet, haiku or a claude-* id"
            )
        effort = _text(m, "effort", 10)
        if effort and effort not in EFFORTS:
            raise SpecError(f"members[{i}].effort must be one of {', '.join(EFFORTS)}")
        parent = m.get("parent")
        if parent is not None and (not isinstance(parent, str) or not AGENT_RE.fullmatch(parent)):
            raise SpecError(f"members[{i}].parent must be an agent id or null")
        pos = int(m.get("position", i))
        sid = _text(m, "session_id", 36)
        if sid:
            try:
                sid = str(uuid.UUID(sid))
            except ValueError as e:
                raise SpecError(f"members[{i}].session_id is not a uuid") from e
        window = re.sub(r"[^a-z0-9-]", "-", f"{role_key}-{pos}".lower())
        managed = mode == "adopted" and m.get("managed") is True
        if managed:  # its id as the window name: never one of the team's own windows, which opening it would replace
            window = re.sub(r"[^a-z0-9-]", "-", aid)[-40:]
        elif mode == "adopted":
            window = _text(m, "window", 40, True)
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", window):
                raise SpecError(
                    f"members[{i}].window must be the existing tmux window name (A-Z a-z 0-9 _ -)"
                )
        members.append(
            Member(
                aid,
                _text(m, "role_title", 80) or role_key.title(),
                role_key,
                parent,
                model,
                effort,
                pos,
                sid or session_uuid(slug, aid),
                window,
                bool(m.get("existing")) and not managed,
                m.get("no_subagents") if isinstance(m.get("no_subagents"), bool) else None,
                managed,
                m.get("remote_control") if isinstance(m.get("remote_control"), bool) else None,
                bool(m.get("brain")),
            )
        )
    taken = [m.window for m in members if not m.managed]
    if clash := next((m for m in members if m.managed and m.window in taken), None):
        raise SpecError(f"{clash.agent_id}: its window name is one of the team's own")
    roots_ = [m for m in members if m.parent is None]
    if len(roots_) != 1:
        raise SpecError(f"the hierarchy needs exactly one root (the lead), found {len(roots_)}")
    for m in members:
        if m.parent is not None and m.parent not in ids:
            raise SpecError(f"{m.agent_id}: parent {m.parent} is not a member")
    for m in members:  # cycle check: every chain must reach the root within len(members) steps
        cur, hops = m, 0
        while cur.parent is not None:
            cur = next(x for x in members if x.agent_id == cur.parent)
            hops += 1
            if hops > len(members):
                raise SpecError("the hierarchy has a cycle")
    if roots_[0].role_key not in ("lead", "custom"):
        raise SpecError("the root of the hierarchy must have role_key lead")
    pol = Policies.from_dict(d.get("policies"))
    if not desktop_roles_ok and pol.desktop_roles:
        raise SpecError("desktop control is not allowed on this host")
    dirs = d.get("directives") or ()
    if not isinstance(dirs, (list, tuple)):
        raise SpecError("directives must be a list")
    return TeamSpec(
        run_id=run_id,
        slug=slug,
        name=_text(d, "name", 80) or slug,
        purpose=_text(d, "purpose", 2000),
        focus=_text(d, "focus", 500),
        host=_text(d, "host", 40) or "mini",
        home_dir=home_dir,
        members=tuple(sorted(members, key=lambda x: (x.position, x.agent_id))),
        policies=pol,
        directives=tuple(dict(x) for x in dirs if isinstance(x, dict))[:20],
        allow_desktop=bool(pol.desktop_roles),
        mode=mode,
        session=session,
    )


def scopes_for(m: Member) -> tuple[str, ...]:
    """§4.2: lead and managers get directives/tasks/rooms; everyone else tasks."""
    return LEAD_SCOPES if m.role_key in ("lead", "manager") or m.parent is None else WORKER_SCOPES


# ---------------------------------------------------------------------------- the hub's wire format (docs/80-agent-teams-api.md §2, §7)
_PERM = {
    "auto": "auto",
    "default": "default",
    "accept_edits": "acceptEdits",
    "bypass_gate": "bypassPermissions",
}  # hub API value -> claude --permission-mode


def policies_from_hub(p: dict[str, Any] | None) -> dict[str, Any]:
    """Map the hub's policy JSON (§2.1: nested objects, bypass_gate...) onto this package's flat Policies keys."""
    p = p or {}

    def sub(key: str) -> dict[str, Any]:
        v = p.get(key)
        return v if isinstance(v, dict) else {}

    cl, cm = sub("compaction_lead"), sub("compaction_members")
    um, wg, dc, qh = (
        sub("usage_monitor"),
        sub("weekly_guard"),
        sub("desktop_control"),
        sub("quiet_hours"),
    )
    lead_mode = {"percent": "pct", "task_boundary": "boundary", "off": "off"}.get(
        str(cl.get("mode", "percent")), "pct"
    )
    mem_mode = {"percent": "pct", "lead": "lead", "off": "off"}.get(
        str(cm.get("mode", "percent")), "pct"
    )
    out: dict[str, Any] = {
        "compaction_lead": lead_mode,
        "compaction_lead_pct": cl.get("percent", 55),
        "compaction_members": mem_mode,
        "compaction_members_pct": cm.get("percent", 55),
        "compaction_mode": "rotate" if p.get("compaction_mode") == "rotate" else "compact",
        "usage_monitor": um.get("enabled", True),
        "usage_pct": um.get("percent", 95),
        "weekly_guard_pct": wg.get("percent", 0) if wg.get("enabled") else 0,
        "permission_mode": _PERM.get(
            str(p.get("permission_mode", "bypass_gate")), "bypassPermissions"
        ),
        "desktop_roles": list(dc.get("allowed_roles") or []),
        "no_subagents": p.get("no_subagents") is True,
        "max_busy": p.get("max_busy") or 0,
        "quiet_hours": f"{qh.get('start', '23:00')}-{qh.get('end', '07:00')}",
        "hard_stop": (p.get("hard_stop") or "")[:16],
        "claude_account": p.get("claude_account") or accounts.MAIN,
    }
    return out


def spec_dict_from_hub(
    payload: dict[str, Any], directives: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    """`GET /v1/provision-runs/{run}/spec` -> the normalised dict parse_spec accepts. Raises SpecError on a shape that is not usable."""
    if not isinstance(payload, dict):
        raise SpecError("spec payload must be an object")
    team = payload.get("team") or {}
    run = payload.get("run") or {}
    if not isinstance(team, dict) or not isinstance(run, dict):
        raise SpecError("spec payload has no team/run")
    members = []
    for m in payload.get("members") or team.get("members") or []:
        if not isinstance(m, dict) or m.get("removed_at") or m.get("cloud"):  # no window here
            continue
        members.append(
            {
                "agent_id": m.get("agent_id"),
                "role_title": m.get("role_title"),
                "role_key": m.get("role_key") or "custom",
                "parent": m.get("parent_agent_id"),
                "model": m.get("model"),
                "effort": m.get("effort") or "",
                "position": m.get("position") or 0,
                "session_id": m.get("session_id") or "",
                "window": str(m.get("tmux_target") or "").partition(":")[2],
                "existing": bool(m.get("agent_ready")),
                "managed": bool(m.get("managed")),
                "no_subagents": m.get("no_subagents"),
                "remote_control": m.get("remote_control"),
                "brain": bool(m.get("brain")),
            }
        )
    pol = payload.get("policies") or team.get("policies")
    return {
        "run_id": run.get("id") or payload.get("run_id"),
        "slug": team.get("id"),
        "name": team.get("name"),
        "purpose": team.get("purpose"),
        "focus": team.get("focus"),
        "kind": team.get("kind", "claude_code"),
        "mode": team.get("mode") or "managed",
        "tmux_session": team.get("tmux_session") or "",
        "host": payload.get("host") or team.get("host"),
        "home_dir": payload.get("home_dir") or team.get("home_dir"),
        "members": members,
        "policies": policies_from_hub(pol if isinstance(pol, dict) else None),
        "directives": directives or [],
    }


def spec_to_dict(spec: TeamSpec) -> dict[str, Any]:
    """The inverse of parse_spec (for the host registry): `parse_spec(spec_to_dict(s), roots)` gives back an equal spec."""
    p = spec.policies
    return {
        "run_id": spec.run_id,
        "slug": spec.slug,
        "name": spec.name,
        "purpose": spec.purpose,
        "focus": spec.focus,
        "kind": "claude_code",
        "mode": spec.mode,
        "tmux_session": spec.session,
        "host": spec.host,
        "home_dir": str(spec.home_dir),
        "members": [
            {
                "agent_id": m.agent_id,
                "role_title": m.role_title,
                "role_key": m.role_key,
                "parent": m.parent,
                "model": m.model,
                "effort": m.effort,
                "position": m.position,
                "session_id": m.session_id,
                "window": m.window,
                "existing": m.existing,
                "managed": m.managed,
                "no_subagents": m.no_subagents,
                "remote_control": m.remote_control,
                "brain": m.brain,
            }
            for m in spec.members
        ],
        "policies": {
            "compaction_lead": p.compaction_lead,
            "compaction_lead_pct": p.compaction_lead_pct,
            "compaction_members": p.compaction_members,
            "compaction_members_pct": p.compaction_members_pct,
            "compaction_mode": p.compaction_mode,
            "usage_monitor": p.usage_monitor,
            "usage_pct": p.usage_pct,
            "weekly_guard_pct": p.weekly_guard_pct,
            "permission_mode": p.permission_mode,
            "claude_account": p.claude_account,
            "desktop_roles": list(p.desktop_roles),
            "no_subagents": p.no_subagents,
            "max_busy": p.max_busy,
            "quiet_hours": p.quiet_hours,
            "hard_stop": p.hard_stop,
        },
        "directives": list(spec.directives),
    }
