#!/usr/bin/env python3
"""PERMISSION-PROMPTS B: a shared `permissions.allow` list for Claude Code, so routine calls stop waiting for a click.

    python3 scripts/permission_allowlist.py --list                what would be allowed
    python3 scripts/permission_allowlist.py --report [--days N]   from this machine's transcripts: prompts before and after
    python3 scripts/permission_allowlist.py --install [--dry-run] add the rules to this account's user settings

The list is from evidence (2026-11-28, sessions that prompt: almost every prompt was the Agent Hub's own tools) and holds only
reading and the hub's everyday coordination. Never here: anything that runs code (shells, interpreters, test or package
runners), deletes, writes files, reaches the network, reads mail or secrets, or manages other agents and teams. Everything
else still asks (and, with HUB_PERMISSION_ASK_MIN, asks on the phone)."""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sys
import time
from collections import Counter
from pathlib import Path

# the hub's read-only tools (tests hold this equal to the registry) ...
HUB_READ = (
    "briefing get_attachment get_card get_directive get_directive_file get_goal get_history get_message handoff ledger_read "
    "list_agent_types list_agents list_directives list_goals list_pipeline list_roles list_rooms list_teams message_status "
    "my_role plan_usage team_info verify_agent whoami whois"
).split()
# ... and the everyday coordination: messages, one's own status and cards. Nothing that creates, removes, pauses or spawns.
HUB_ROUTINE = (
    "ack ack_directive add_pipeline_task ask_directive ask_owner block_task claim_task move_task react read_inbox "
    "report_directive send set_status team_post unblock_task update_task wait_for_message working_on write_handoff"
).split()
BRAIN_READ = (
    "backlinks brain_index get_note graph_stats list_notes list_proposals list_tags list_types neighbors path_between "
    "read_note recent_changes search_notes unresolved_links"
).split()
HUB_SERVERS = ("hub", "plugin_agent-hub_hub", "claude_ai_Agent_Hub")
BRAIN_SERVERS = ("brain", "claude_ai_Agent_Brain")
SHELL = ("Bash(claude --version)", "Bash(git --version)", "Bash(cmp:*)")


def rules() -> list[str]:
    hub = [f"mcp__{s}__{t}" for s in HUB_SERVERS for t in (*HUB_READ, *HUB_ROUTINE)]
    brain = [f"mcp__{s}__{t}" for s in BRAIN_SERVERS for t in BRAIN_READ]
    return [*hub, *brain, *SHELL]


def settings_path() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "settings.json"


def install(dry_run: bool = False) -> str:
    """Add what is missing; nothing else in the file changes and nothing is ever removed."""
    path = settings_path()
    try:
        data = json.loads(path.read_text()) if path.exists() and path.stat().st_size else {}
    except ValueError:
        return f"skipped the permission list: {path} is not JSON (left as it is)"
    permissions = data.get("permissions", {}) if isinstance(data, dict) else None
    allow = permissions.get("allow", []) if isinstance(permissions, dict) else None
    if not isinstance(allow, list):
        return f"skipped the permission list: {path} has an unexpected shape (left as it is)"
    missing = [r for r in rules() if r not in allow]
    if not missing:
        return f"ok      the permission list is already in {path}"
    if dry_run:
        return f"[dry-run] would add {len(missing)} allow rule(s) to {path}"
    data["permissions"] = {**permissions, "allow": [*allow, *missing]}
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as f:  # in place: a symlinked or 0600 file stays one
        f.write(json.dumps(data, indent=2) + "\n")
    return f"set     {len(missing)} allow rule(s) added to {path}"


# ---- the evidence -------------------------------------------------------------------------------------------------------
PROMPTING_MODES = ("default", "acceptEdits", "auto")
THROWAWAY = re.compile(r"-private-(tmp|var)|scratchpad|-demo$|-logs$|librarian|Jarvis-")
# what Claude Code runs without asking anyway (approximately: its own read-only set)
BUILT_IN = re.compile(
    r"^(ls|cat|head|tail|grep|rg|find|wc|diff|stat|du|df|cd|pwd|echo|which|git (status|log|diff|show))$"
)
NEVER_ASKS = {"Read", "Grep", "Glob", "ToolSearch", "Skill", "TodoWrite"}


def _program(command: str) -> str:
    first = re.sub(r"^(cd\s+\S+\s*(&&|;)\s*)+", "", command.strip()).split("\n")[0]
    try:
        words = shlex.split(re.split(r"[|;&]", first)[0])
    except ValueError:
        words = first.split()
    while words and re.match(r"^\w+=", words[0]):
        words = words[1:]
    if not words:
        return ""
    return " ".join(words[:2]) if words[0] == "git" and len(words) > 1 else words[0]


def covered(tool: str, given: dict) -> bool:
    if tool != "Bash":
        return tool in rules()
    command = str(given.get("command") or "").strip()
    if re.search(r"[;&|<>`$\n]", command):  # a compound command is never matched by these
        return False
    return any(
        command == r[5:-1] or (r.endswith(":*)") and (command + " ").startswith(r[5:-3] + " "))
        for r in SHELL
    )


def report(days: int = 45, projects: Path | None = None) -> str:
    projects = projects or Path.home() / ".claude" / "projects"
    before: Counter[str] = Counter()
    after: Counter[str] = Counter()
    sessions = 0
    for f in projects.glob("*/*.jsonl"):
        if f.stat().st_mtime < time.time() - days * 86400 or THROWAWAY.search(f.parent.name):
            continue
        mode, used = None, False
        for line in f.read_text(errors="ignore").splitlines():
            try:
                d = json.loads(line)
            except ValueError:
                continue
            mode = d.get("permissionMode") or mode
            content = (d.get("message") or {}).get("content")
            if mode not in PROMPTING_MODES or not isinstance(content, list):
                continue
            for b in content:
                if not isinstance(b, dict) or b.get("type") != "tool_use":
                    continue
                used = True
                tool, given = str(b.get("name")), b.get("input") or {}
                if tool in NEVER_ASKS:
                    continue
                key = f"Bash {_program(str(given.get('command', '')))}" if tool == "Bash" else tool
                if tool == "Bash" and BUILT_IN.match(key[5:]):
                    continue
                before[key] += 1
                if not covered(tool, given):
                    after[key] += 1
        sessions += used
    lines = [
        f"{sessions} session(s) in a prompting mode, last {days} days (an estimate: transcripts do not record the prompts)",
        f"calls that would ask: {sum(before.values())} before, {sum(after.values())} with this list",
    ]
    lines += [f"  still asks: {k} x{n}" for k, n in after.most_common(12)]
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    what = ap.add_mutually_exclusive_group(required=True)
    what.add_argument("--list", action="store_true")
    what.add_argument("--report", action="store_true")
    what.add_argument("--install", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--days", type=int, default=45)
    a = ap.parse_args()
    print("\n".join(rules()) if a.list else report(a.days) if a.report else install(a.dry_run))
    return 0


if __name__ == "__main__":
    sys.exit(main())
