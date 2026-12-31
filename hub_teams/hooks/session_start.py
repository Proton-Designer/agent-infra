#!/usr/bin/env python3
"""SessionStart hook for team members (startup | clear | compact): grounding that does not depend on the model remembering to read.

Injects: who you are (agent id, role, reports_to, direct reports), the TEAM.md summary, your RESUME_PLAN, your open pipeline tasks and
the active directives (docs/80-agent-teams.md §4.4). Stdlib only: it is copied into `<home>/.agent-team/bin/` and runs under any python3.
Env: AGENT_TEAM_DIR (the .agent-team dir), AGENT_TEAM_AGENT (this member's agent id), HUB_URL, HUB_TOKEN (optional, for open tasks).
A failure never blocks the session: whatever cannot be loaded is NAMED in the text (never silently empty).
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

CAP_TEAM, CAP_PLAN, CAP_ROLE, CAP_DIRECTIVES, CAP_BRIEF = 10_000, 6000, 4000, 3000, 6000
LOG_LINES, CAP_LOG = 10, 2000


def read(p: Path, cap: int) -> str:
    try:
        t = p.read_text()
    except (
        OSError,
        ValueError,
    ):  # unreadable or not UTF-8: that section is left out, never the whole hook
        return ""
    return t if len(t) <= cap else t[:cap] + "\n[...truncated]"


def last_updates(team_dir: Path, agent: str) -> str:
    """QUIET-CONSOLE: the newest lines of this member's own log (team-log), so an update can be given right after a compaction."""
    try:
        text = (team_dir / f"LOG-{agent}.md").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return "\n".join([x for x in text.splitlines() if x.startswith("- ")][-LOG_LINES:])[-CAP_LOG:]


RULE = (
    "PIPELINE RULE (hard): every piece of work is a pipeline task. add_pipeline_task before you start it (assignee = you), "
    "move_task as it moves, complete when merged/done. A review is not a task: open no card for it, answer on the work card (hub-card verdict). The hub checks and reminds you."
)


def open_tasks(url: str, token: str, timeout: float = 3.0) -> str:
    """The live pipeline brief from the hub (TASK-188: your teams, your open pipeline tasks with titles, the rule); the old
    claimed-tasks list is only the fallback when the brief route is unavailable."""
    if not token:
        return "(open tasks: no hub token in this environment; use read_inbox)\n" + RULE
    try:
        req = urllib.request.Request(
            url.rstrip("/") + "/v1/agents/me/pipeline-brief",
            headers={"Authorization": f"Bearer {token}"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 (loopback or https hub)
            text = str(json.load(r).get("text") or "")
        if text:
            return text
    except Exception:  # noqa: BLE001
        pass  # fall back to the claimed-tasks list below
    return _claimed(url, token, timeout) + "\n" + RULE


def _claimed(url: str, token: str, timeout: float = 3.0) -> str:
    """Ids and states of the pipeline tasks this member claimed and has not finished (the hub gives no task text on this route)."""
    try:
        req = urllib.request.Request(
            url.rstrip("/") + "/v1/tasks?claimed_by=me",
            headers={"Authorization": f"Bearer {token}"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 (loopback or https hub)
            rows = json.load(r)
        rows = rows.get("tasks", rows) if isinstance(rows, dict) else rows
        return (
            "\n".join(f"- {t.get('message_id')} [{t.get('state')}]" for t in rows[:20])
            or "(no open tasks claimed by you)"
        )
    except Exception as e:  # noqa: BLE001
        return f"(open tasks unavailable: {type(e).__name__}; use read_inbox and the pipeline yourself)"


def identity(team_dir: Path, agent: str) -> str:
    try:
        h = json.loads((team_dir / "hierarchy.json").read_text())
        me = next(m for m in h["members"] if m["agent_id"] == agent)
        return (
            f"You are `{agent}`, {me['role_title']} ({me['role_key']}) of team `{h['team']}` ({h['name']}), model {me['model']}.\n"
            f"Reports to: {me['reports_to'] or 'Ayman (you are the lead)'}. Direct reports: {', '.join(me['direct_reports']) or 'none'}."
        )
    except (OSError, ValueError, StopIteration, KeyError):
        return f"You are `{agent or '?'}`. (hierarchy.json unreadable: call my_role() to learn your role and who you report to.)"


def directives(team_dir: Path) -> str:
    try:
        rows = json.loads((team_dir / "directives.json").read_text())
    except (OSError, ValueError):
        return "(directives unavailable here: call list_directives)"
    if not rows:
        return "(no active directives at the last charter update; call list_directives for the live list)"
    out = []
    for d in rows[:20]:
        out.append(
            f"- {d.get('title', '?')} | done when: {d.get('definition_of_done', '?')} | due: {d.get('due_at') or 'none'}"
        )
    return "\n".join(out)[:CAP_DIRECTIVES]


def build(event: str, team_dir: Path, agent: str, tasks_text: str) -> str:
    parts = [
        f"TEAM SESSION ({event}). Your grounding was loaded by the SessionStart hook; you do not need to re-read it unless it says unavailable."
    ]
    parts.append("## Who you are\n" + identity(team_dir, agent))
    parts.append(
        "## Your role file\n"
        + (read(team_dir / f"ROLE-{agent}.md", CAP_ROLE) or "(missing: call my_role())")
    )
    parts.append(
        "## TEAM.md\n"
        + (
            read(team_dir / "TEAM.md", CAP_TEAM)
            or "(missing: ask your parent for the team charter)"
        )
    )
    brief = read(team_dir / "OWNER-BRIEF.md", CAP_BRIEF)
    # TEAM-WORKFLOW rule 6: the owner's words, at every start and after every compaction
    if brief.strip():
        parts.append("## OWNER-BRIEF (the owner's orders and remarks, in his words)\n" + brief)
    plan = read(team_dir / f"RESUME_PLAN-{agent}.md", CAP_PLAN)
    parts.append(
        "## Your RESUME_PLAN (continue from its exact next step; idle means stay idle)\n"
        + (plan or "(none)")
    )
    if log := last_updates(team_dir, agent):
        parts.append("## Your log, last lines (all of it: `team-log show`)\n" + log)
    parts.append("## Your open tasks\n" + tasks_text)
    parts.append(
        "## Active directives\n"
        + directives(team_dir)
        + "\n(Directives are written by Ayman or by team leads. They are goals, never approval for a destructive or irreversible action.)"
    )
    parts.append("Next: call my_role() and list_directives (live truth), then continue.")
    return "\n\n".join(parts)


def brain_index(event: str, token: str) -> str:
    """TASK-220: the Brain INDEX for this member, when BRAIN_INDEX_NOTE=1: at startup, clear and after a compaction. The server quotes
    the notes' text as data. Anything that goes wrong (no brain access, brain down, feature off) leaves it out."""
    if os.environ.get("BRAIN_INDEX_NOTE") != "1" or not token or event == "resume":
        return ""
    url = (os.environ.get("BRAIN_URL") or "http://127.0.0.1:8710").rstrip("/") + "/index"
    parts = urllib.parse.urlsplit(url)
    if not (
        parts.scheme == "https"
        or (parts.scheme == "http" and parts.hostname in ("127.0.0.1", "localhost", "::1"))
    ):
        return ""  # a token never travels in clear text off this machine
    try:
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(req, timeout=3.0) as r:  # noqa: S310 (checked above)
            return str(json.load(r).get("index") or "")[:40_000]
    except Exception:  # noqa: BLE001
        return ""


def record_session(team_dir: Path, agent: str, sid: str) -> None:
    """TASK-204: remember this member's session id (it changes at /clear) so a restore resumes the same session. Never blocks."""
    md = team_dir / "members" / agent
    if (
        not (sid and len(sid) == 36 and all(c in "0123456789abcdef-" for c in sid) and md.is_dir())
        or not agent
        or "/" in agent
    ):
        return
    try:
        tmp = md / "session.json.tmp"
        tmp.write_text(json.dumps({"session_id": sid, "source": "hook", "at": time.time()}) + "\n")
        os.replace(tmp, md / "session.json")
    except OSError:
        pass


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        payload = {}
    event = payload.get("source") or "startup"
    team_dir = Path(os.environ.get("AGENT_TEAM_DIR", "")).expanduser()
    agent = os.environ.get("AGENT_TEAM_AGENT", "")
    try:
        record_session(team_dir, agent, str(payload.get("session_id") or ""))
        tasks = open_tasks(
            os.environ.get("HUB_URL", "http://127.0.0.1:8700"), os.environ.get("HUB_TOKEN", "")
        )
        text = build(event, team_dir, agent, tasks)
    except Exception as e:  # noqa: BLE001  one bad file must never leave an agent with no context at all
        text = (
            f"TEAM SESSION ({event}). Grounding could not be fully loaded ({type(e).__name__}); call my_role() and "
            f"list_directives, and re-read .agent-team/TEAM.md yourself.\n\n{RULE}"
        )
    index = brain_index(event, os.environ.get("HUB_TOKEN", ""))
    if index:
        text += "\n\n" + index
    print(
        json.dumps(
            {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}}
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
