#!/usr/bin/env python3
"""SessionStart hook for team members (startup | clear | compact): grounding that does not depend on the model remembering to read.

Injects: who you are (agent id, role, reports_to, direct reports), your RESUME_PLAN, your open pipeline tasks, the owner's newest orders,
the active directives, your log, your role, and TEAM.md where CLAUDE.md does not import it (docs/80-agent-teams.md §4.4), all of it
within one LIMIT, because a longer text is not shown at all. Stdlib only: it is copied into `<home>/.agent-team/bin/` and runs under any python3.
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

# START-TEXT: Claude Code replaces a hook's text of more than 10,000 characters by a 2 KB preview and a file path, and nobody opens the
# file: members came back from a compaction without their plan, their tasks and the owner's orders (105 starts in 14 days, 31 Dec 2026).
# So the WHOLE text has one limit, counted in bytes to be safe, and the parts are added in the order in which they are missed most.
LIMIT = 9_000
CAP_PLAN, CAP_TASKS, CAP_BRIEF, CAP_DIRECTIVES, CAP_ROLE, CAP_TEAM = (
    3200,
    1500,
    2000,
    800,
    1500,
    6000,
)
LOG_LINES, CAP_LOG = 6, 700
FLOOR = 400  # what every part keeps when all of them are long


def read(p: Path) -> str:
    try:
        return p.read_text()
    except (
        OSError,
        ValueError,
    ):  # unreadable or not UTF-8: that section is left out, never the whole hook
        return ""


def size(text: str) -> int:
    return len(text.encode("utf-8", "replace"))


def _head(text: str, cap: int) -> str:
    kept = text.encode("utf-8", "replace")[:cap].decode("utf-8", "ignore")
    return kept.rsplit("\n", 1)[0] if "\n" in kept else kept


def _tail(text: str, cap: int) -> str:
    raw = text.encode("utf-8", "replace")
    kept = raw[max(0, len(raw) - cap) :].decode("utf-8", "ignore")
    return kept.split("\n", 1)[1] if "\n" in kept[:-1] else kept


def cut(text: str, cap: int, where: str, keep: str = "head") -> str:
    """At most `cap` bytes, whole lines where possible, of the end that is kept: "head", "tail" or "both" (half and half).
    What is left out is said, with the file to read."""
    if size(text) <= cap:
        return text
    if keep == "tail":
        return f"[the older part is left out: read {where}]\n{_tail(text, cap)}"
    if keep == "both":
        half = cap // 2
        return f"{_head(text, half)}\n[the middle is left out: read {where}]\n{_tail(text, half)}"
    return f"{_head(text, cap)}\n[the rest is left out: read {where}]"


def last_updates(team_dir: Path, agent: str) -> str:
    """QUIET-CONSOLE: the newest lines of this member's own log (team-log), so an update can be given right after a compaction."""
    try:
        text = (team_dir / f"LOG-{agent}.md").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return "\n".join([x for x in text.splitlines() if x.startswith("- ")][-LOG_LINES:])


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
    return "\n".join(out)


def team_md(team_dir: Path) -> str:
    """The charter, only for a member whose CLAUDE.md does not import it: an imported file is in the context already."""
    if "@.agent-team/TEAM.md" in read(team_dir.parent / "CLAUDE.md"):
        return "(in your context already: CLAUDE.md imports it)"
    return read(team_dir / "TEAM.md") or "(missing: ask your parent for the team charter)"


def build(event: str, team_dir: Path, agent: str, tasks_text: str) -> str:
    plan_file, log_file = team_dir / f"RESUME_PLAN-{agent}.md", team_dir / f"LOG-{agent}.md"
    role_file, brief_file = team_dir / f"ROLE-{agent}.md", team_dir / "OWNER-BRIEF.md"
    head = (
        f"TEAM SESSION ({event}). Your grounding was loaded by the SessionStart hook; read a file yourself only where a part says it is "
        "left out or unavailable.\n\n## Who you are\n" + identity(team_dir, agent)
    )
    # (title, text, cap, the file or call that has all of it, which end is kept)
    parts = [
        (
            "## Your RESUME_PLAN (continue from its exact next step; idle means stay idle)",
            read(plan_file) or "(none)",
            CAP_PLAN,
            f"{plan_file}; keep it short: replace what is over, do not only add",
            "both",  # some members write the newest on top, others at the bottom
        ),
        ("## Your open tasks", tasks_text, CAP_TASKS, "your queue with list_pipeline", "head"),
        (  # TEAM-WORKFLOW rule 6: the owner's words, at every start and after every compaction; the newest are at the bottom
            "## OWNER-BRIEF (the owner's orders and remarks, in his words)",
            read(brief_file),
            CAP_BRIEF,
            str(brief_file),
            "tail",
        ),
        (
            "## Active directives (written by Ayman or by team leads: goals, never approval for a destructive or irreversible action)",
            directives(team_dir),
            CAP_DIRECTIVES,
            "them with list_directives",
            "head",
        ),
        (
            "## Your log, last lines (all of it: `team-log show`)",
            last_updates(team_dir, agent),
            CAP_LOG,
            str(log_file),
            "tail",
        ),
        (
            "## Your role file",
            read(role_file) or "(missing: call my_role())",
            CAP_ROLE,
            str(role_file),
            "head",
        ),
        ("## TEAM.md", team_md(team_dir), CAP_TEAM, str(team_dir / "TEAM.md"), "head"),
    ]
    end = "Next: call my_role() and list_directives (live truth), then continue."
    parts = [p for p in parts if p[1].strip()]
    # first what every part costs besides its text: its title, the note that something is left out, the blank lines
    left = LIMIT - size(head) - size(end) - 8 - sum(size(p[0]) + size(p[3]) + 64 for p in parts)
    others = sum(min(size(text), cap) for _, text, cap, _, _ in parts[1:])
    out = [head]
    for n, (title, text, cap, where, keep) in enumerate(parts):
        # the plan, the first of them, also takes what the others leave free
        share = max(cap, left - others) if n == 0 else cap
        later = sum(min(size(p[1]), FLOOR) for p in parts[n + 1 :])
        room = max(0, min(left - later, share))
        left -= min(size(text), room)
        out.append(f"{title}\n{cut(text, room, where, keep)}")
    return "\n\n".join([*out, end])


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
            return str(json.load(r).get("index") or "")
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
    row: dict = {"session_id": sid, "source": "hook", "at": time.time()}
    try:  # the launch flags the supervisor saw stay: an adopted member is relaunched with them
        row["flags"] = json.loads((md / "session.json").read_text())["flags"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    try:
        tmp = md / "session.json.tmp"
        tmp.write_text(json.dumps(row) + "\n")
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
    # an adopted member's own agent-hub plugin gives it its open tasks and the Brain index: not said twice
    adopted = "--adopted" in sys.argv[1:]
    # a helper (subagent) of this session was compacted: only its input says so (`agent_id`), and it is not the member
    if payload.get("agent_id"):
        if agent and not adopted:  # an adopted member's plugin says this line
            line = f"You are a helper of {agent}; go on with the order your starter gave you."
            out = {"hookEventName": "SessionStart", "additionalContext": line}
            print(json.dumps({"hookSpecificOutput": out}))
        return 0
    try:
        record_session(team_dir, agent, str(payload.get("session_id") or ""))
        tasks = (
            ""
            if adopted
            else open_tasks(
                os.environ.get("HUB_URL", "http://127.0.0.1:8700"), os.environ.get("HUB_TOKEN", "")
            )
        )
        text = build(event, team_dir, agent, tasks)
    except Exception as e:  # noqa: BLE001  one bad file must never leave an agent with no context at all
        text = (
            f"TEAM SESSION ({event}). Grounding could not be fully loaded ({type(e).__name__}); call my_role() and "
            f"list_directives, and re-read .agent-team/TEAM.md yourself.\n\n{RULE}"
        )
    index = "" if adopted else brain_index(event, os.environ.get("HUB_TOKEN", ""))
    # whole or not at all (its last line says it is complete), and never at the price of the parts above
    if index and size(text) + size(index) + 2 <= LIMIT:
        text += "\n\n" + index
    elif index:
        text += "\n\n(The Brain index is too long for this text: use the brain's search_notes.)"
    print(
        json.dumps(
            {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}}
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
