"""TASK-152c: the console's TeamsSource on the REAL teams service (hub/teams/*, docs/80-agent-teams-api.md §0).

One short-lived DbTeams per request, bound to the signed-in owner's AuthContext: every read and write goes through the same
service functions (and so the same permission checks, audit rows and notifications) as REST and MCP. The templates keep the shapes
the fixture source defined; this module is the only place that knows the contract's field names."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hub.agents.label import owner_label, short_labels
from hub.auth.deps import AuthContext
from hub.console import claude_view, picker, timefmt
from hub.console import teams_data as td
from hub.db.conn import Database
from hub.machines import service as machines
from hub.messages import attachments as atts
from hub.rooms.errors import HubError
from hub.teams import common as cm
from hub.teams import derive, directive_files, late, ledger, reports, reviews
from hub.teams import directives as dirs
from hub.teams import files as tfiles
from hub.teams import pipeline as pipe
from hub.teams import provision as prov
from hub.teams import service as svc
from hub.teams import stats as tstats
from hub.teams import status as tstatus

RUN_STEPS = ("validate", "identities", "charter", "grounding", "launch", "kickoff", "supervisor")
STEP_STATE = {
    "ok": "done",
    "skipped": "done",
    "running": "running",
    "failed": "failed",
    "pending": "pending",
}
ROLE_TITLES = {"lead": "Lead", "manager": "Manager", "engineer": "Engineer", "reviewer": "Reviewer"}


def _now() -> datetime:
    return datetime.now(UTC)


def _parse(iso: str | None) -> datetime | None:
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return None


def _hours_since(iso: str | None) -> float:
    d = _parse(iso)
    return max(0.0, (_now() - d).total_seconds() / 3600) if d else 0.0


def _expand_home(p: Any) -> Any:
    """'~/dev/x' -> the absolute path the service wants (the hub runs as the same user as the hosts)."""
    s = str(p or "")
    return str(Path.home()) + s[1:] if s == "~" or s.startswith("~/") else p


def _wrap(e: HubError) -> td.TeamsError:
    detail = e.detail
    if isinstance(detail, dict):
        errs = detail.get("errors")
        if isinstance(errs, list) and errs:
            msg = "; ".join(
                f"{x.get('field', '')}: {x.get('message', '')}".strip(": ") for x in errs[:4]
            )
        else:
            msg = str(detail.get("message") or detail.get("code") or "refused")
    else:
        msg = str(detail)
    if isinstance(e, svc.RunPending):
        return td.Busy(msg)
    return (td.NotFound if e.status_code == 404 else td.TeamsError)(msg)


# the wizard's Desktop control choices as the API's role_keys (hub_teams/launcher.py desktop_allowed matches on role_key)
DESKTOP_ROLES: dict[str, tuple[str, ...]] = {
    "denied": (),
    "lead": ("lead",),
    "lead_managers": ("lead", "manager"),
}
_QUIET = re.compile(r"^((?:[01]\d|2[0-3]):[0-5]\d)-((?:[01]\d|2[0-3]):[0-5]\d)$")


def _desktop_flat(roles: list[str]) -> str:
    for k, v in DESKTOP_ROLES.items():
        if sorted(roles) == sorted(v):
            return k
    return ", ".join(roles)


def flat_policies(p: dict[str, Any]) -> dict[str, Any]:
    """The contract's nested policy JSON (§2.1) as the flat strings describe_policies() reads."""

    def pct(d: Any, key_off: str = "off") -> str:
        if isinstance(d, dict):
            if d.get("enabled") is False or d.get("mode") == "off":
                return key_off
            if d.get("mode") in ("task_boundary", "lead"):
                return str(d["mode"])
            return str(d.get("percent", ""))
        return str(d if d is not None else key_off)

    cl, cmem, um, wg = (
        p.get("compaction_lead"),
        p.get("compaction_members"),
        p.get("usage_monitor"),
        p.get("weekly_guard"),
    )
    dc = p.get("desktop_control") or {}
    rt = p.get("reports_to") or {}
    qh = p.get("quiet_hours") or {}
    return {
        "compaction_lead": pct(cl),
        "compaction_members": pct(cmem),
        "compaction_mode": {"checkpoint_compact": "checkpoint"}.get(
            str(p.get("compaction_mode")), str(p.get("compaction_mode") or "checkpoint")
        ),
        "usage_monitor": pct(um),
        "weekly_guard": pct(wg),
        "permission": str(p.get("permission_mode") or "bypass_gate"),
        "desktop": _desktop_flat(dc.get("allowed_roles") or []),
        "max_busy": str(p.get("max_busy") or "all"),
        "reports_to": "ayman"
        if rt.get("kind") in (None, "owner")
        else str(rt.get("team_id") or "nobody"),
        "quiet_hours": "none"
        if not (qh.get("start") and qh.get("end")) or qh["start"] == qh["end"]
        else f"{qh['start']}-{qh['end']}",
        "hard_stop": str(p.get("hard_stop") or "none"),
        "claude_account": str(p.get("claude_account") or "main"),
    }


def nested_policies(flat: dict[str, Any]) -> dict[str, Any]:
    """The wizard's flat values as the contract's JSON; keys the wizard did not set keep the service's defaults."""
    out: dict[str, Any] = {}

    def num(v: Any, lo: int, hi: int) -> int | None:
        try:
            n = int(str(v))
        except ValueError:
            return None
        return n if lo <= n <= hi else None

    if (n := num(flat.get("compaction_lead"), 40, 80)) is not None:
        out["compaction_lead"] = {"mode": "percent", "percent": n}
    elif flat.get("compaction_lead") in ("off", "task_boundary"):
        out["compaction_lead"] = {"mode": flat["compaction_lead"]}
    if (n := num(flat.get("compaction_members"), 40, 80)) is not None:
        out["compaction_members"] = {"mode": "percent", "percent": n}
    elif flat.get("compaction_members") in ("off", "lead"):
        out["compaction_members"] = {"mode": flat["compaction_members"]}
    if flat.get("compaction_mode") in ("checkpoint", "checkpoint_compact"):
        out["compaction_mode"] = "checkpoint_compact"
    elif flat.get("compaction_mode") == "rotate":
        out["compaction_mode"] = "rotate"
    if flat.get("usage_monitor") == "off":
        out["usage_monitor"] = {"enabled": False, "percent": 95}
    elif (n := num(flat.get("usage_monitor"), 90, 99)) is not None:
        out["usage_monitor"] = {"enabled": True, "percent": n}
    if flat.get("claude_account"):
        out["claude_account"] = str(flat["claude_account"])
    if flat.get("permission") in ("auto", "default", "accept_edits", "bypass_gate"):
        out["permission_mode"] = flat["permission"]
    if (
        flat.get("desktop") in DESKTOP_ROLES
    ):  # the wizard's three choices; anything else keeps the service default (denied)
        out["desktop_control"] = {"allowed_roles": list(DESKTOP_ROLES[flat["desktop"]])}
    q = str(flat.get("quiet_hours") or "")
    if (
        q == "none"
    ):  # start == end: no quiet hours (pipeline._in_quiet_hours never treats it as quiet)
        out["quiet_hours"] = {"start": "00:00", "end": "00:00"}
    elif m := _QUIET.match(q):
        out["quiet_hours"] = {"start": m.group(1), "end": m.group(2)}
    return out


def avg_label(seconds: float | None) -> str:
    """The average time to finish as people read it: '5 min', '3.5 h', '2.2 d'; '' (shown as '-') when nothing counted (TASK-193)."""
    if seconds is None:
        return ""
    num = lambda x: f"{x:.1f}".removesuffix(".0")  # noqa: E731
    if seconds < 3600:
        return f"{max(1, round(seconds / 60))} min"
    if seconds < 86400:
        return f"{num(seconds / 3600)} h"
    return f"{num(seconds / 86400)} d"


class RealBus:
    """The service's event bus seen as the console's: a queue of {'kind': ...} dicts (the page refetches the named regions)."""

    class _Q:
        def __init__(self) -> None:
            self.q = cm.BUS.open()

        async def get(self) -> dict[str, Any]:
            type_, data = await self.q.get()
            if type_ == cm.RESYNC:
                return {"kind": "resync"}
            head = type_.split(".")[0]
            return {
                "kind": {"directive": "directive", "task": "task"}.get(head, "team"),
                "team": data.get("team_id"),
                "id": data.get("task_id") or data.get("directive_id"),
            }

    def subscribe(self) -> Any:
        return RealBus._Q()

    def unsubscribe(self, q: Any) -> None:
        cm.BUS.close(q.q)

    def publish(self, **ev: Any) -> None:  # events come from the service itself
        return None


class DbTeams(td.TeamsSource):
    """Console source backed by hub/teams/*. `available` is True; `real` marks it for the routes that must not touch fixtures."""

    real = True
    writable = True
    available = True
    bus = RealBus()  # type: ignore[assignment]

    def __init__(self, db: Database, state: Any, ctx: AuthContext) -> None:
        self.db, self.state, self.ctx = db, state, ctx

    # ---- shaping -----------------------------------------------------------------------------------------
    async def _names(self, ids: list[str]) -> dict[str, str]:
        if not ids:
            return {}
        rows = await self.db.fetchall(
            f"SELECT id, display_name FROM agents WHERE id IN ({','.join('?' * len(ids))})",
            tuple(ids),
        )
        return {r["id"]: (r["display_name"] or "") for r in rows}

    def _member(self, m: dict[str, Any], names: dict[str, str]) -> dict[str, Any]:
        status = m.get("status") or "offline"
        if status == "down":
            status = "offline"
        return {
            **m,
            "name": owner_label(
                m["agent_id"],
                n if (n := names.get(m["agent_id"])) and n != m["agent_id"] else m["role_title"],
            ),
            "status": status,
            "ctx_pct": m.get("ctx_pct"),  # TASK-194: None = unknown, never 0
            "working_on": m.get("working_on"),
            "last_active_h": _hours_since(m.get("last_active") or m.get("reported_at")),
            "last_active": (
                td.ago(_hours_since(m.get("last_active") or m.get("reported_at"))) + " ago"
            )
            if (m.get("last_active") or m.get("reported_at"))
            else "never",
        }

    async def _team_view(
        self, t: dict[str, Any], stats: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        members = t.get("members") or []
        names = await self._names([m["agent_id"] for m in members])
        ms = [self._member(m, names) for m in members]
        team = str(
            t.get("name") or ""
        )  # the chart shows the name alone: the team is the page, the id is in title=
        short = short_labels(
            {
                m["agent_id"]: (  # as `name`: an agent whose only name is its id goes by its role
                    n
                    if (n := names.get(m["agent_id"])) and n != m["agent_id"]
                    else m.get("role_title"),
                    [team],
                )
                for m in members
            }
        )
        ms = [{**m, "short": short[m["agent_id"]]} for m in ms]
        host = await machines.host_state(self.db, str(t.get("host") or ""))
        down = host if host["known"] and not host["up"] else None
        tid = str(t.get("id") or "")
        out_of = await claude_view.teams_out(self.db, self.state, _now(), tid)
        if down and str(t.get("status") or "") in ("running", "paused"):
            ms = [
                {**m, "status": "offline"} for m in ms
            ]  # a closed laptop: nobody there is working
        else:
            down = None
        out = {
            **t,
            "members": ms,
            "policies": flat_policies(t.get("policies") or {}),
            "busy": sum(1 for m in ms if m["status"] == "busy"),
            "warn_ctx": any((m["ctx_pct"] or 0) > 70 for m in ms),
        }
        out["state"] = tstatus.derive(
            str(t.get("status") or ""),
            [m["status"] for m in ms],
            await tstatus.load_pause(self.db, str(t.get("id") or "")),
            down,
            out_of.get(tid, ""),
        )  # TASK-196: the one label the card and the team page show
        out["machine"] = {
            "host": host["host"],
            "label": host["label"],
            "up": host["up"] or not host["known"],
        }
        st = self._stats_view(stats) if stats else {}
        out["stats"] = st
        out["late"] = st.get("late", 0)
        out["health"] = "late" if out["late"] else "ok"
        return out

    @staticmethod
    def _stats_view(s: dict[str, Any]) -> dict[str, Any]:
        ot = s.get("on_time") or {"n": 0, "m": 0}
        cap = s.get("capacity") or {}
        return {
            "on_time": ot["n"],
            "on_time_of": ot["m"],
            "on_time_pct": round(100 * ot["n"] / ot["m"])
            if ot["m"]
            else None,  # TASK-193: never "100%" of nothing
            "finished_4w": s.get("finished_4w", 0),
            "series": s.get("finished_series") or [0] * 8,
            "avg_days": s.get(
                "avg_days_to_finish"
            ),  # None = nothing finished that counts: shown as "-"
            "avg_label": avg_label(s.get("avg_seconds_to_finish")),
            "capacity_used": cap.get("busy", 0),
            "capacity_total": cap.get("limit") or cap.get("total", 0),
            "late": s.get("late", 0),
            "active": 0,
            "today": s.get("today"),
        }

    # ---- reads -------------------------------------------------------------------------------------------
    async def teams(self) -> list[dict[str, Any]]:
        out = []
        for card in await tstats.all_team_cards(self.db, self.ctx):
            try:
                full = await svc.get_team(self.db, self.ctx, card["team"]["id"])
            except HubError:
                continue
            out.append(await self._team_view(full, card["stats"]))
        return out

    async def team(self, tid: str) -> dict[str, Any] | None:
        try:
            t = await svc.get_team(self.db, self.ctx, tid)
            return await self._team_view(t, await tstats.team_stats(self.db, self.ctx, tid))
        except HubError:
            return None

    async def controls(self, tid: str) -> dict[str, Any] | None:
        """The team plus what its buttons need: the run in progress, or why the last one failed."""
        team = await self.team(tid)
        if team is not None:
            team |= await prov.button_state(self.db, tid)
        return team

    # ---- members (TEAM-MEMBERS-UI): the service checks, audits, says it in the room and queues the host's edit run
    async def add_member(self, tid: str, spec: dict[str, Any]) -> str:
        try:
            m = await svc.add_member(self.db, self.state, self.ctx, tid, spec)
        except HubError as e:
            raise _wrap(e) from None
        return str(m["agent_id"])

    async def update_member(self, tid: str, agent_id: str, fields: dict[str, Any]) -> None:
        try:
            await svc.update_member(self.db, self.state, self.ctx, tid, agent_id, **fields)
        except HubError as e:
            raise _wrap(e) from None

    async def remove_member(self, tid: str, agent_id: str) -> None:
        try:
            await svc.remove_member(self.db, self.state, self.ctx, tid, agent_id)
        except HubError as e:
            raise _wrap(e) from None

    async def member_action(self, tid: str, agent_id: str, action: str) -> None:
        try:
            await svc.member_lifecycle(self.db, self.state, self.ctx, tid, agent_id, action)
        except HubError as e:
            raise _wrap(e) from None

    async def stopped_members(self, tid: str) -> set[str]:
        t = await self.team(tid)
        return await svc.stopped_members(self.db, t["id"]) if t else set()

    async def host_removal(self, tid: str) -> bool:
        t = await self.team(tid)
        return t is not None and await svc.host_removal(self.db, t["id"], str(t.get("mode") or ""))

    async def remove_team(self, tid: str, delete: bool) -> None:
        try:
            await svc.delete_team(
                self.db, self.state, self.ctx, tid, delete_files=delete, confirm=delete
            )
        except HubError as e:
            raise _wrap(e) from None

    async def stats(self, tid: str) -> dict[str, Any]:
        try:
            return self._stats_view(await tstats.team_stats(self.db, self.ctx, tid))
        except HubError:
            return {}

    async def everyone_extra(self) -> dict[str, Any]:
        rows = await self.db.fetchall(
            "SELECT m.agent_id, m.team_id FROM team_members m JOIN teams t ON t.id=m.team_id "
            "WHERE m.removed_at IS NULL AND t.status!='archived'"
        )
        return {"team_of": {r["agent_id"]: r["team_id"] for r in rows}}

    async def _team_names(self) -> dict[str, tuple[str, str]]:
        rows = await self.db.fetchall("SELECT id, name, color FROM teams")
        return {r["id"]: (r["name"], r["color"]) for r in rows}

    def _directive_view(
        self, d: dict[str, Any], tnames: dict[str, tuple[str, str]]
    ) -> dict[str, Any]:
        due = _parse(d.get("due_at"))
        status = (
            "archived"
            if d.get("archived") or d["status"] == "dropped"
            else "completed"
            if d["status"] == "done"
            else "active"
        )
        name, color = tnames.get(d.get("team_id") or "", (None, "slate"))
        prog = d.get("progress") or {"done": 0, "total": 0}
        return {
            **d,
            "status": status,
            "paused": d["status"] == "paused",
            "done": prog["done"],
            "total": prog["total"],
            "assignees": [
                {"kind": a["kind"], "id": a.get("agent_id") or a.get("team_id")}
                for a in d.get("assignees", [])
            ],
            "due_in_days": (due - _now()).days + 1 if due and due >= _now() else None,
            "team_name": name,
            "team_color": color,
            "files": d.get("files", []),
        }

    async def directives(
        self, status: str = "active", team: str = "", agent: str = "", q: str = ""
    ) -> list[dict[str, Any]]:
        try:
            r = await dirs.list_directives(
                self.db,
                self.ctx,
                team=team or None,
                status=status or "active",
                assignee=agent or None,
                limit=100,
            )
        except HubError:
            return []
        tn = await self._team_names()
        rows = [self._directive_view(d, tn) for d in r["directives"]]
        waits = await self._waiting_on_owner()
        for d in rows:  # WORK-PROJECTS: what a project card says at a glance
            open_ = d["status"] == "active"
            d["waiting_you"] = open_ and d["id"] in waits
            d["needs_owner"] = open_ and not d["assignees"] and not d["team_id"]
        if q:
            rows = [d for d in rows if q.lower() in d["title"].lower()]
        return rows

    async def _waiting_on_owner(self) -> set[str]:
        """Projects with an unanswered question, or a task blocked on Ayman."""
        rows = await self.db.fetchall(
            "SELECT goal_id AS id FROM goal_questions WHERE answered_at IS NULL"
            " UNION SELECT t.goal_id FROM task_blockers b JOIN tasks t ON t.message_id=b.task_id"
            " WHERE b.resolved_at IS NULL AND b.on_kind='owner' AND t.goal_id IS NOT NULL"
        )
        return {r["id"] for r in rows}

    async def directive(self, did: str) -> dict[str, Any] | None:
        try:
            d = await dirs.get_directive(self.db, self.ctx, did)
        except HubError:
            return None
        v = self._directive_view(d, await self._team_names())
        v["tasks"] = [
            {
                "title": t["title"],
                "stage": t["stage"],
                "id": t["id"],
                "assignee": t.get("assignee_id"),
            }
            for t in d.get("tasks", [])
        ]
        v["history"] = [
            (str(h.get("at", "")), f"{h.get('action', '')} by {h.get('actor', '')}".strip())
            for h in d.get("history", [])
        ]
        return v

    async def task(self, task_id: str) -> dict[str, Any] | None:
        try:
            t = await pipe.get_task(self.db, self.ctx, task_id)
        except HubError:
            return None
        rows = await self.db.fetchall(
            "SELECT at, detail FROM audit_log WHERE target=? AND action IN ('task.stage','task.note') ORDER BY at, id",
            (task_id,),
        )
        events = []
        for a in rows:
            dd = cm.loads(a["detail"], {})
            events.append(
                {"at": a["at"], "to": dd.get("to"), "note": (dd.get("note") or "").strip()}
            )
        extra = await self.db.fetchone(
            "SELECT claimed_at FROM tasks WHERE message_id=?", (task_id,)
        )
        g = (
            await self.db.fetchone("SELECT id, title FROM goals WHERE id=?", (t["directive_id"],))
            if t.get("directive_id")
            else None
        )
        view = td.task_view(
            {
                **t,
                "assignee": t.get("assignee_id"),
                "claimed_at": extra["claimed_at"] if extra else None,
            },
            events,
            {"id": g["id"], "title": g["title"]} if g else None,
        )
        view["ledger"] = await ledger.shown(self.db, task_id)  # TASK-243
        view["handin"] = t.get("handin")
        view["late"] = late.marks(t)
        view["reviews"] = reviews.words(t.get("reviews", []))
        return view

    async def tasks(self, tid: str) -> list[dict[str, Any]]:
        try:
            r = await pipe.list_pipeline(self.db, self.ctx, tid, include_complete="recent")
        except HubError:
            return []
        out = []
        open_lines = await ledger.counts(
            self.db, [t["id"] for st in cm.STAGES for t in r["stages"].get(st, [])]
        )
        git = await derive.snapshot(self.db)
        checked, differs = set(git.get("checked", [])), git.get("mismatch", {})
        above = await derive.parents(self.db) if derive.ON else set()
        for st in cm.STAGES:
            for t in r["stages"].get(st, []):
                out.append(
                    {
                        "id": t["id"],
                        "team_id": t["team_id"],
                        "title": t["title"],
                        "stage": st,
                        "assignee": t.get("assignee_id"),
                        "age": td.ago(float(t.get("age_s") or 0) / 3600),
                        "age_h": float(t.get("age_s") or 0) / 3600,
                        "directive_id": t.get("directive_id"),
                        "open_lines": open_lines.get(t["id"], {}).get("open", 0),
                        "blocker": t.get("blocker"),
                        "parked": t.get("parked"),
                        "late": late.marks(t),
                        "reviews": reviews.words(t.get("reviews", [])),
                        "priority": t.get("priority", "normal"),
                        "moves": list(pipe.moves(t, parent=t["id"] in above)),
                        "git": {
                            "ago": td.ago(_hours_since(git["at"])),
                            "differs": differs.get(t["id"]),
                        }
                        if t["id"] in checked
                        else None,
                    }
                )
        return out

    async def messages(self, tid: str) -> list[dict[str, Any]]:
        t = await self.db.fetchone("SELECT room_id FROM teams WHERE id=?", (tid,))
        if t is None or not t["room_id"]:
            return []
        rows = await self.db.fetchall(
            "SELECT id, sender_id, body, created_at FROM messages WHERE room_id=? AND kind='text' ORDER BY seq DESC LIMIT 40",
            (t["room_id"],),
        )
        out = [
            {
                "id": r["id"],
                "from": r["sender_id"],
                "text": r["body"],
                "at": td.ago(_hours_since(r["created_at"])) + " ago",
                "at_h": _hours_since(r["created_at"]),
            }
            for r in reversed(rows)
        ]
        return await atts.attach(self.db, out)  # TASK-165: `attachments` on every message dict

    async def files(self, tid: str) -> dict[str, Any]:
        try:
            f = await tfiles.list_files(self.db, self.ctx, tid)
            links = await svc.list_links(self.db, self.ctx, tid)
        except HubError:
            return {"files": [], "links": [], "used_mb": 0, "quota_mb": td.TEAM_QUOTA_MB}
        return {
            "files": f["files"],
            "links": [{"label": x["label"], "url": x["url"]} for x in links],
            "used_mb": round(f.get("used_bytes", 0) / 1_048_576, 1),
            "quota_mb": round(f.get("quota_bytes", td.TEAM_QUOTA_MB * 1_048_576) / 1_048_576),
        }

    async def needs_you(self) -> list[dict[str, Any]]:
        try:
            items = await pipe.needs_you(self.db, self.ctx)
        except HubError:
            return []
        return [
            {
                "task_id": i["task_id"],
                "team_id": i["team_id"],
                "title": i["title"],
                "reason": i["reason"],
                "age": td.ago(_hours_since(i.get("since"))),
            }
            for i in items
        ]

    async def assignable(self) -> dict[str, Any]:
        rows = await self.db.fetchall(
            "SELECT a.id, a.display_name, "
            "(SELECT COUNT(*) FROM tasks t WHERE t.assignee_id=a.id AND t.state IN ('submitted','working','input_required','review')) AS queue "
            "FROM agents a WHERE a.revoked_at IS NULL AND a.kind NOT IN ('human','voice') AND a.id != 'selftest-echo' ORDER BY a.id LIMIT 200"
        )
        teams = await self.db.fetchall(
            "SELECT id, name, color FROM teams WHERE status!='archived' ORDER BY name"
        )
        everyone = await self.db.fetchall(
            "SELECT a.id, a.display_name, a.kind, a.lifecycle, a.scopes, a.expires_at, a.revoked_at, p.status, p.connected,"
            " p.heartbeat_at, (SELECT COUNT(*) FROM tasks t WHERE t.assignee_id=a.id AND t.state IN"
            " ('submitted','working','input_required','review')) AS queue"
            " FROM agents a LEFT JOIN presence p ON p.agent_id=a.id WHERE a.revoked_at IS NULL AND a.id != 'selftest-echo'"
        )
        live = await self.db.fetchall(
            "SELECT id, name, lead_agent_id FROM teams WHERE status!='archived'"
        )
        members = await self.db.fetchall(
            "SELECT team_id, agent_id, role_title, parent_agent_id, position FROM team_members WHERE removed_at IS NULL"
        )
        return {
            "agents": [
                {
                    "id": r["id"],
                    "name": owner_label(r["id"], r["display_name"]),
                    "queue": r["queue"],
                }
                for r in rows
            ],
            "teams": [{"id": t["id"], "name": t["name"], "color": t["color"]} for t in teams],
            **picker.build(
                [dict(r) for r in everyone], [dict(t) for t in live], [dict(m) for m in members]
            ),
        }

    async def hosts(self) -> list[dict[str, Any]]:
        """Where a team can be made: Mac mini (this hub's machine) always; another machine once ITS team-supervisor has reported.
        `online` = reporting now; an asleep machine is still offered, and a run for it waits ("waiting for MacBook to wake")."""
        out = []
        for h, label in td.HOSTS:
            st = await machines.host_state(self.db, h)
            if h == "mini":
                out.append(
                    {
                        "id": h,
                        "label": label,
                        "online": st["up"] or not st["known"],
                        "state": ""
                        if st["up"] or not st["known"]
                        else f"asleep or offline since {td.ago(_hours_since(st['since']))} ago",
                        "offered": True,
                    }
                )
                continue
            if not st["known"]:
                out.append(
                    {
                        "id": h,
                        "label": label,
                        "online": False,
                        "state": "no team-supervisor yet: install it with scripts/setup-macbook.sh --teams",
                        "offered": False,
                    }
                )
                continue
            out.append(
                {
                    "id": h,
                    "label": label,
                    "online": st["up"],
                    "state": "online"
                    if st["up"]
                    else f"asleep or offline since {td.ago(_hours_since(st['since']))} ago",
                    "offered": True,
                }
            )
        return out

    async def save_file(self, tid: str, name: str, data: bytes) -> dict[str, Any]:
        try:
            row, _created = await tfiles.save_file(self.db, self.state, self.ctx, tid, name, data)
        except HubError as e:
            raise _wrap(e) from None
        return row

    async def open_file(self, tid: str, fid: str) -> tuple[dict[str, Any], Any] | None:
        try:
            return await tfiles.open_file(self.db, self.state, self.ctx, tid, fid)
        except HubError:
            return None

    # ---- writes ------------------------------------------------------------------------------------------
    async def move_task(
        self,
        task_id: str,
        stage: str,
        on_kind: str = "",
        on_id: str = "",
        reason: str = "",
        team_id: str = "",
    ) -> dict[str, Any]:
        try:
            cur = await pipe.get_task(self.db, self.ctx, task_id)
            if team_id and cur["team_id"] != team_id:
                raise td.NotFound("no such task")
            if stage == "blocked":
                if on_kind not in ("agent", "team", "owner") or not on_id or not reason.strip():
                    raise td.TeamsError("blocked needs who it is blocked on and why")
                t = await pipe.block_task(
                    self.db, self.state, self.ctx, task_id, on_kind, on_id, reason.strip()[:500]
                )
            else:
                # his drag to the backlog parks it: the reason is his to give, not asked for
                note = (reason.strip() or "parked from the board") if stage == "backlog" else None
                t = await pipe.move_task(self.db, self.state, self.ctx, task_id, stage, note)
        except HubError as e:
            raise _wrap(e) from None
        return {"id": t["id"], "stage": t["stage"]}

    async def add_task(self, team_id: str, title: str, assignee: str = "") -> dict[str, Any]:
        title = " ".join((title or "").split())[:200]
        if not title:
            raise td.TeamsError("a task needs a title")
        try:
            return await pipe.add_task(
                self.db, self.state, self.ctx, team_id, title, "", assignee=assignee or None
            )
        except HubError as e:
            raise _wrap(e) from None

    async def create_directive(
        self, *, scope: str, title: str, done: str, due: str, details: str, assignees: list[str],
        past_ok: bool = False, file_ids: list[str] | None = None,
    ) -> dict[str, Any]:  # fmt: skip
        missing = []
        if not " ".join((title or "").split()):
            missing.append("a title")
        if not (done or "").strip():
            missing.append("a definition of done")
        if not assignees:
            missing.append("someone to assign it to")
        if missing:
            raise td.TeamsError("Still needed: " + ", ".join(missing))
        assign: dict[str, Any] = (
            {"team_id": assignees[0]} if scope == "team" else {"agent_ids": assignees}
        )
        try:
            return await dirs.create_directive(
                self.db,
                self.state,
                self.ctx,
                title=" ".join(title.split())[:200],
                definition_of_done=done.strip(),  # too long is refused, never silently cut (F11)
                due_at=self._due(due, past_ok),
                details=(details or "").strip() or None,
                assign=assign,
                file_ids=file_ids,
            )
        except HubError as e:
            raise _wrap(e) from None

    def _due(self, day: str, past_ok: bool = False) -> str | None:
        """End of that day where Ayman is, in UTC. A day already over needs an explicit yes."""
        if not day:
            return None
        end = timefmt.day_given(day, end=True)
        if end is None:
            raise td.TeamsError("the due date must be a date")
        if end < _now() and not past_ok:
            raise td.TeamsError(
                "That date is in the past. Pick a later one, or tick the box to keep it."
            )
        return cm.due(day)

    async def upload_directive_file(self, name: str, data: bytes) -> dict[str, Any]:
        try:
            return await directive_files.upload(self.db, self.state, self.ctx, name, data)
        except HubError as e:
            raise _wrap(e) from None

    async def directive_file(self, did: str, file_id: str) -> tuple[dict[str, Any], Path]:
        try:
            return await dirs.open_file(self.db, self.state, self.ctx, did, file_id)
        except HubError as e:
            raise _wrap(e) from None

    async def directive_action(self, did: str, action: str, form: dict[str, str]) -> None:
        """Answer, accept / send back, pause / resume / cancel, edit: Ayman's own actions (TASK-210 part B)."""
        try:
            if action == "answer":
                await reports.answer(
                    self.db,
                    self.state,
                    self.ctx,
                    did,
                    form.get("question_id", ""),
                    form.get("answer", ""),
                )
            elif action == "decide":
                await reports.decide(
                    self.db,
                    self.state,
                    self.ctx,
                    did,
                    form.get("report_id", ""),
                    form.get("verdict") == "accept",
                    form.get("note", ""),
                )
            elif action == "status":
                status = {"pause": "paused", "resume": "active", "cancel": "dropped"}.get(
                    form.get("to", "")
                )
                if status is None or (status == "dropped" and form.get("confirm") != "yes"):
                    raise td.TeamsError(
                        "Confirm that you want to cancel it." if status else "unknown action"
                    )
                await dirs.update_directive(self.db, self.state, self.ctx, did, status=status)
            elif action == "edit":
                seen = form.get("version", "")
                if not seen.isdigit():
                    raise td.TeamsError("Reopen the project and make your edit again.")
                now = await dirs.get_directive(self.db, self.ctx, did)
                sets: dict[str, Any] = {}
                for key in ("title", "definition_of_done", "details"):
                    # compared with what the drawer showed (same version): only what Ayman altered is written as his
                    old = cm.clean_text(now[key])
                    if (
                        key == "title" and old
                    ):  # a browser shows a title without its line breaks (rows from before they were refused)
                        old = old.replace("\n", "")
                    if key in form and cm.clean_text(form[key]) != old:
                        sets[key] = form[
                            key
                        ]  # the service normalises it, like every other writer's
                if form.get("due"):  # empty = leave the date as it is
                    sets["due_at"] = self._due(form["due"], form.get("past_ok") == "yes")
                if not sets:
                    raise td.TeamsError("Nothing changed.")
                await dirs.update_directive(
                    self.db, self.state, self.ctx, did, expect_version=int(seen), **sets
                )
            else:
                raise td.TeamsError("unknown action")
        except HubError as e:
            raise _wrap(e) from None

    async def post_message(self, tid: str, text: str, attachments: list[str] | None = None) -> None:
        try:
            await svc.team_post(
                self.db, self.state, self.ctx, tid, text.strip()[:4000], attachments=attachments
            )
        except HubError as e:
            raise _wrap(e) from None

    async def set_team_status(self, tid: str, action: str) -> dict[str, Any]:
        if action not in ("start", "stop", "pause", "resume"):
            raise td.TeamsError("unknown action")
        try:
            return await svc.lifecycle(self.db, self.state, self.ctx, tid, action)
        except HubError as e:
            raise _wrap(e) from None

    def _spec(self, spec: dict[str, Any]) -> dict[str, Any]:
        ms = spec.get("members") or []
        members = [
            {
                "key": str(i),
                "role_title": m.get("role_title")
                or ROLE_TITLES.get(m.get("role_key", ""), "Member"),
                "role_key": m.get("role_key", "custom"),
                "parent_key": None if m.get("parent") in (None, "") else str(m["parent"]),
                "model": m.get("model") or "sonnet",
                "effort": m.get("effort"),
            }
            for i, m in enumerate(ms)
        ]
        return {
            "id": spec.get("slug"),
            "name": spec.get("name"),
            "color": spec.get("color") or "blue",
            "purpose": spec.get("purpose") or "",
            "focus": spec.get("focus") or "",
            "kind": "claude_code",
            "host": spec.get("host"),
            "home_dir": _expand_home(spec.get("home_dir")),
            "policies": nested_policies(spec.get("policies") or {}),
            "members": members,
            "first_job": spec.get("first_job"),
        }

    async def create_team(self, spec: dict[str, Any]) -> dict[str, Any]:
        try:
            r = await svc.create_team(self.db, self.state, self.ctx, self._spec(spec))
        except HubError as e:
            raise _wrap(e) from None
        return {
            "id": r["run"]["id"],
            "steps": [{"step": s, "state": "pending", "detail": ""} for s in RUN_STEPS],
            "i": 0,
        }

    async def set_focus(self, tid: str, focus: str) -> None:
        try:
            await svc.update_team(self.db, self.state, self.ctx, tid, focus=focus)
        except HubError as e:
            raise _wrap(e) from None

    async def set_account(self, tid: str, account: str) -> None:
        try:
            await svc.update_team(
                self.db, self.state, self.ctx, tid, policies={"claude_account": account}
            )
        except HubError as e:
            raise _wrap(e) from None

    # ---- provisioning progress -----------------------------------------------------------------------------
    async def run_events(self, run_id: str) -> AsyncIterator[dict[str, Any]] | None:
        try:
            run = await prov.get_run(self.db, self.ctx, run_id)
        except HubError:
            return None
        return self._stream(run["team_id"], run_id)

    async def _stream(self, team_id: str, run_id: str) -> AsyncIterator[dict[str, Any]]:
        steps: dict[str, dict[str, str]] = {
            s: {"state": "pending", "detail": ""} for s in RUN_STEPS
        }

        def view(done: bool = False, failed: str = "") -> dict[str, Any]:
            lst = [
                {"step": k, "state": v["state"], "detail": v["detail"]} for k, v in steps.items()
            ]
            return {
                "id": run_id,
                "steps": lst,
                "i": sum(1 for s in lst if s["state"] == "done"),
                "failed": failed,
            }

        try:
            async for ev, data in prov.stream(self.db, self.ctx, team_id, run_id):
                if ev == "run":
                    for r in data["run"].get("steps", []):
                        steps[r["step"]] = {
                            "state": STEP_STATE.get(r["state"], "pending"),
                            "detail": str(r.get("detail") or ""),
                        }
                elif ev == "step":
                    steps[data["step"]] = {
                        "state": STEP_STATE.get(data["state"], "pending"),
                        "detail": str(data.get("detail") or ""),
                    }
                elif ev == "done":
                    if data.get("state") == "succeeded":
                        for v in steps.values():
                            v["state"] = "done"
                    elif not any(v["state"] == "failed" for v in steps.values()):
                        nxt = next((k for k, v in steps.items() if v["state"] != "done"), None)
                        if nxt:
                            steps[nxt] = {"state": "failed", "detail": "the run failed"}
                    yield view(True)
                    return
                elif ev == "resync":
                    return
                else:
                    continue
                yield view()
        except HubError:
            return


__all__ = ["DbTeams", "RealBus", "flat_policies", "nested_policies"]
