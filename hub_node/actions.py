"""The wake-action allowlist: parse and validate a hub request into argv lists, or reject it.

The hub is trusted to ask for wakes, not to choose commands: only `resume` and `tmux` exist, the
prompt text and tmux text are constants here, targets must match strict patterns, and unknown keys
are refused. For `resume` the hub names only a session id: the working directory, the config dir
and the token file come from what SessionStart recorded on THIS machine (hub_node/session.py), and
the MCP config handed to claude is written by the node itself, never taken from the request.
The resumed child is locked down: only the node-built hub MCP server, no built-in tools, no
permission prompts, a spending cap, and no project settings or hooks. Everything returns argv
lists for `create_subprocess_exec`; no shell is ever involved.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

PROMPT = "Check your hub inbox."  # the only text `claude -p` is ever given
TMUX_TEXT = "Check your hub inbox"
ALLOWED_TOOLS = "mcp__hub__*"
PERMISSION_MODE = "dontAsk"  # anything not pre-approved is denied, never prompted
SETTING_SOURCES = "user"  # no project/local settings or hooks from the session's cwd
ACTIONS = ("resume", "tmux")

WAKE_ID = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")  # a ULID
SESSION_ID = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$", re.IGNORECASE
)
PANE = re.compile(r"^(%[0-9]{1,6}|[A-Za-z0-9_-]{1,40}:[0-9]{1,3}\.[0-9]{1,3})$")

RESUME_KEYS = frozenset({"session_id"})
RESUME_HINT_KEYS = frozenset(
    {"session_id", "cwd", "config_dir"}
)  # hints: honoured only under roots
TMUX_KEYS = frozenset({"pane"})
REQUEST_KEYS = frozenset({"id", "action", "target", "count", "room"})  # count/room: informational


class Rejected(Exception):
    """The request is not an allowed wake action. `code` is short and content-free."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Command:
    argv: list[str]
    env: dict[str, str] = field(default_factory=dict)
    cwd: str | None = None


@dataclass(frozen=True)
class Plan:
    """What to run for one wake: commands in order, plus a key used for local rate limiting."""

    wake_id: str
    action: str
    key: str
    commands: list[Command]
    precheck_pane: str | None = None  # tmux: the pane must exist before keys are sent to it


@dataclass(frozen=True)
class Binaries:
    claude: str
    tmux: str
    path: str  # PATH given to children (fixed, not inherited)
    home: Path
    max_budget_usd: float = 0.50  # per resumed run (claude --max-budget-usd)
    extra_env: tuple[tuple[str, str], ...] = ()  # USER, LANG, TMPDIR: explicit, never inherited


@dataclass(frozen=True)
class Resolved:
    """What the node knows locally about a session it may resume."""

    cwd: Path
    config_dir: Path
    mcp_config: Path  # written by the node, in its own state directory


Resolver = Callable[[str, Mapping[str, Any]], Resolved]


def _inside(path: Path, home: Path) -> bool:
    try:
        path.relative_to(home)
    except ValueError:
        return False
    return True


def _dir(value: Any, home: Path, code: str) -> Path:
    if not isinstance(value, str) or not value or "\x00" in value or not value.startswith("/"):
        raise Rejected(code)
    p = Path(value).resolve()  # resolves symlinks: a link out of $HOME does not pass
    if not p.is_dir() or not _inside(p, home) or p == home:
        raise Rejected(code)
    return p


def plan(request: Any, bins: Binaries, resolve: Resolver) -> Plan:
    """Validate one hub wake request. Raises Rejected; never executes anything."""
    if not isinstance(request, Mapping) or not set(request) <= REQUEST_KEYS:
        raise Rejected("bad_request")
    wake_id = request.get("id")
    if not isinstance(wake_id, str) or not WAKE_ID.fullmatch(wake_id):
        raise Rejected("bad_id")
    action, target = request.get("action"), request.get("target")
    if action not in ACTIONS:
        raise Rejected("action_not_allowed")
    if not isinstance(target, Mapping):
        raise Rejected("bad_target")
    if action == "resume":
        return _plan_resume(wake_id, target, bins, resolve)
    return _plan_tmux(wake_id, target, bins)


def _plan_resume(
    wake_id: str, target: Mapping[str, Any], bins: Binaries, resolve: Resolver
) -> Plan:
    keys = set(target)
    if keys != RESUME_KEYS and keys != RESUME_HINT_KEYS:
        raise Rejected("bad_target")
    session = target["session_id"]
    if not isinstance(session, str) or not SESSION_ID.fullmatch(session):
        raise Rejected("bad_session_id")
    session = session.lower()
    info = resolve(session, target)  # raises Rejected: unknown session, bad record, bad token file
    argv = [
        bins.claude,
        "-p",
        PROMPT,
        "--resume",
        session,
        "--strict-mcp-config",  # only the node-built hub server: no user/project MCP servers
        "--mcp-config",
        str(info.mcp_config),
        "--allowedTools",
        ALLOWED_TOOLS,
        "--tools",
        "",  # no built-in tools at all
        "--permission-mode",
        PERMISSION_MODE,
        "--max-budget-usd",
        f"{bins.max_budget_usd:.2f}",
        "--setting-sources",
        SETTING_SOURCES,
    ]
    env = {
        "PATH": bins.path,
        "HOME": str(bins.home),
        "CLAUDE_CONFIG_DIR": str(info.config_dir),
        **dict(bins.extra_env),
    }
    return Plan(wake_id, "resume", f"resume:{session}", [Command(argv, env, str(info.cwd))])


def _plan_tmux(wake_id: str, target: Mapping[str, Any], bins: Binaries) -> Plan:
    if set(target) != TMUX_KEYS:
        raise Rejected("bad_target")
    pane = target["pane"]
    if not isinstance(pane, str) or not PANE.fullmatch(pane):
        raise Rejected("bad_pane")
    env = {"PATH": bins.path, "HOME": str(bins.home), **dict(bins.extra_env)}
    cmds = [
        Command([bins.tmux, "send-keys", "-t", pane, "-l", TMUX_TEXT], env),
        Command([bins.tmux, "send-keys", "-t", pane, "Enter"], env),
    ]
    return Plan(wake_id, "tmux", f"tmux:{pane}", cmds, precheck_pane=pane)


def list_panes_command(bins: Binaries) -> Command:
    return Command(
        [
            bins.tmux,
            "list-panes",
            "-a",
            "-F",
            "#{pane_id} #{session_name}:#{window_index}.#{pane_index}",
        ],
        {"PATH": bins.path, "HOME": str(bins.home), **dict(bins.extra_env)},
    )
