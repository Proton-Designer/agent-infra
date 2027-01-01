"""TWO-ACCOUNTS: which Claude config folder an always-on service runs under. One file, one line per service,
`service=/full/folder`; no line, no file = the default (~/.claude), as before. Written by scripts/claude_account.py, read by
scripts/librarian.sh, the hub's librarian gate and Jarvis. Standard library only (the script loads this file on its own).

AGENT-HOMES: also the one approval Ayman gives for his always-on agents (scripts/claude_account.py approve-agents). It covers
every service in SERVICES that starts in a folder, at the home named HERE (never one from the environment); a new service is
covered by the review of the change that adds it. The file records his yes; it is not a lock: any program running as him could
write it."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

SERVICES = ("librarian", "jarvis-orch", "jarvis-haiku", "jarvis-nightly")
_FOLDER = re.compile(r"/[A-Za-z0-9._/@+-]+")
MAIN = "main"  # the first account, ~/.claude
LABEL = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
# every service is in exactly one of HOMES and HEADLESS (tests/hub_teams/test_agent_homes.py)
HOMES = {
    "librarian": ".agent-infra/librarian",
    "jarvis-orch": "Jarvis/orchestrator",
}  # under the user's home
HEADLESS = {
    "jarvis-haiku": "claude -p (Jarvis haiku_brain.py): asks nothing",
    "jarvis-nightly": "claude -p (Jarvis consolidate.sh): asks nothing",
}
BYPASS = ("jarvis-orch",)  # already runs in bypass mode; no other service is switched to it


def approval_file() -> Path:
    return Path.home() / ".agent-infra" / "agents-approved"


def approved() -> bool:
    try:
        return approval_file().read_text().startswith("approved ")
    except (OSError, ValueError):
        return False


def covers(service: str, home: Path | str) -> bool:
    """The approval is there and `home` really is the folder the code names for `service` (a link elsewhere is not)."""
    if service not in HOMES or not approved():
        return False
    return os.path.realpath(home) == os.path.join(os.path.realpath(Path.home()), HOMES[service])


def path() -> Path:
    return Path(
        os.environ.get("CLAUDE_ACCOUNTS_FILE") or "~/.agent-infra/claude-accounts"
    ).expanduser()


def team_folder(label: str) -> Path | None:
    """TEAM-ACCOUNT: the config folder of a team's account. The hub names only the label ("claude-b" = ~/.claude-b), never a path.
    None = the first account: CLAUDE_CONFIG_DIR must stay unset for ~/.claude, or Claude Code looks for another Keychain login."""
    if label == MAIN:
        return None
    if not LABEL.fullmatch(label):
        raise ValueError("bad account label")
    return Path.home() / f".{label}"


def not_ready(label: str) -> str:
    """Why a team cannot start on this account on this machine; "" when it can. Reads the folder only, and names no address."""
    home = team_folder(label)
    if home is None:
        return ""
    try:
        state = json.loads((home / ".claude.json").read_bytes())
    except (OSError, ValueError):
        state = None
    if not isinstance(state, dict) or not state.get("oauthAccount"):
        return f"the Claude account '{label}' is not signed in on this machine: in the hub, open Claude accounts and tap Sign in again"
    return ""


def folder(service: str, file: Path | None = None) -> Path | None:
    """The folder the service is switched to, None for the default. A line that is not a plain full path counts as none."""
    try:
        lines = (file or path()).read_text().splitlines()
    except OSError:
        return None
    for line in lines:
        name, eq, value = line.partition("=")
        if eq and name.strip() == service and _FOLDER.fullmatch(value.strip()):
            return Path(value.strip())
    return None
