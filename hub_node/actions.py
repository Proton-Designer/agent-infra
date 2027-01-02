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

from hub_teams import typeonce

# The only text `claude -p` is ever given. Content-free (ADR 0008): it names the tool call, never what woke the session.
# mentions_only first: a wake is a DM or an @mention, and a plain read_inbox returns room backlog oldest-first (TASK-084).
PROMPT = "Check your hub inbox: call read_inbox with mentions_only=true first (direct messages and mentions are what woke you), then anything else."
TMUX_TEXT = "Check your hub inbox: read_inbox with mentions_only=true first"
ALLOWED_TOOLS = "mcp__hub__*"
PERMISSION_MODE = "dontAsk"  # anything not pre-approved is denied, never prompted
SETTING_SOURCES = "user"  # no project/local settings or hooks from the session's cwd
ACTIONS = ("resume", "tmux", "codex", "cloud_session")
CLOUD_SESSION = re.compile(r"^(session|cse)_[A-Za-z0-9]{8,64}$")
TEAM_LAUNCH = "team_launch"  # docs/80 §4.5: the hub names a provision RUN id only; this machine pulls the spec from the hub
RUN_ID = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")  # a ULID

WAKE_ID = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")  # a ULID
SESSION_ID = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$", re.IGNORECASE
)
PANE = re.compile(r"^(%[0-9]{1,6}|[A-Za-z0-9_-]{1,40}:[0-9]{1,3}\.[0-9]{1,3})$")

# The hub names only the session (cwd/config_dir may ride along as hints; the node ignores them and
# uses what SessionStart recorded on this machine). tmux never takes a pane from the hub.
TARGET_KEYS = frozenset({"session_id"})
TARGET_HINT_KEYS = frozenset({"session_id", "cwd", "config_dir"})
CODEX_KEYS = frozenset({"port", "thread_id", "session_id"})
THREAD_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
AGENT_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
REQUEST_KEYS = frozenset(
    {"id", "action", "target", "count", "room", "agent_id"}
)  # count/room: info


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
    socket: str | None = None  # tmux: the server that pane is in
    codex: tuple[int, str | None] | None = (
        None  # (port on 127.0.0.1, thread id): `commands` is then the tmux fallback
    )


@dataclass(frozen=True)
class Binaries:
    claude: str
    tmux: str
    path: str  # PATH given to children (fixed, not inherited)
    home: Path
    max_budget_usd: float = 0.50  # per resumed run (claude --max-budget-usd)
    extra_env: tuple[
        tuple[str, str], ...
    ] = ()  # USER, LOGNAME, LANG, TMPDIR: explicit, never inherited
    repo: str = ""  # HUB_REPO for resumed claude (the plugin hook finds the repo with it)
    machine: str = ""  # HUB_MACHINE for resumed claude (the plugin hook names the machine with it)
    uv: str = ""  # team_launch runs `uv run python -m hub_teams run <run id>` in the node's repo


@dataclass(frozen=True)
class Resolved:
    """What the node knows locally about a session it may resume."""

    cwd: Path
    config_dir: Path
    agent_id: str  # the hub agent that owns the session (from the SessionStart record)
    mcp_config: Path | None = None  # resume only: written by the node, in its own state directory
    tmux_pane: str | None = None  # the pane SessionStart recorded ($TMUX_PANE), if any
    tmux_socket: str | None = (
        None  # and the socket of its server; None (an older record) = the default server
    )


Resolver = Callable[[str, Mapping[str, Any], str], Resolved]  # (session_id, target, action)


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
    if action == TEAM_LAUNCH:
        return _plan_team_launch(wake_id, target, bins)
    if action not in ACTIONS:
        raise Rejected("action_not_allowed")
    if not isinstance(target, Mapping):
        raise Rejected("bad_target")
    if action == "codex":
        return _plan_codex(wake_id, request.get("agent_id"), target, bins, resolve)
    if action == "cloud_session":
        return _plan_cloud(wake_id, target, bins)
    if set(target) != TARGET_KEYS and set(target) != TARGET_HINT_KEYS:
        raise Rejected("bad_target")
    session = target["session_id"]
    if not isinstance(session, str) or not SESSION_ID.fullmatch(session):
        raise Rejected("bad_session_id")
    session = session.lower()
    agent = request.get("agent_id")
    if not isinstance(agent, str) or not AGENT_ID.fullmatch(agent):
        raise Rejected("bad_agent_id")
    info = resolve(session, target, action)  # raises Rejected: unknown session, bad record, ...
    if info.agent_id != agent:  # the record belongs to a different agent than the one being woken
        raise Rejected("agent_mismatch")
    if action == "resume":
        return _plan_resume(wake_id, session, info, bins)
    return _plan_tmux(wake_id, info, bins)


def _plan_codex(
    wake_id: str, agent: Any, target: Mapping[str, Any], bins: Binaries, resolve: Resolver
) -> Plan:
    """The hub names a port (the host is the node's constant) and at most a thread and a tmux session to fall back on."""
    if not {"port"} <= set(target) <= CODEX_KEYS:
        raise Rejected("bad_target")
    port, thread = target["port"], target.get("thread_id")
    if isinstance(port, bool) or not isinstance(port, int) or not 1024 <= port <= 65535:
        raise Rejected("bad_port")
    if thread is not None and (not isinstance(thread, str) or not THREAD_ID.fullmatch(thread)):
        raise Rejected("bad_thread_id")
    if not isinstance(agent, str) or not AGENT_ID.fullmatch(agent):
        raise Rejected("bad_agent_id")
    commands: list[Command] = []
    pane: str | None = None
    sock: str | None = None
    session = target.get("session_id")
    if session is not None:
        if not isinstance(session, str) or not SESSION_ID.fullmatch(session):
            raise Rejected("bad_session_id")
        try:  # the same rules as a tmux wake: only the pane this machine recorded for that agent's session
            info = resolve(session.lower(), target, "tmux")
            if info.agent_id == agent:
                fallback = _plan_tmux(wake_id, info, bins)
                commands, pane, sock = fallback.commands, fallback.precheck_pane, fallback.socket
        except Rejected:
            pass  # no usable doorbell here: the app-server is still worth trying
    return Plan(
        wake_id,
        "codex",
        f"codex:{port}",
        commands,
        precheck_pane=pane,
        socket=sock,
        codex=(port, thread),
    )


def _plan_cloud(wake_id: str, target: Mapping[str, Any], bins: Binaries) -> Plan:
    """A follow-up into a running cloud session: the fixed doorbell line (ADR 0008) to a session the hub named by its id. It
    runs as whoever is signed in on this machine; nothing of a local session is used or sent."""
    if set(target) != {"session_id"}:
        raise Rejected("bad_target")
    sid = target["session_id"]
    if not isinstance(sid, str) or not CLOUD_SESSION.fullmatch(sid):
        raise Rejected("bad_session_id")
    if not bins.claude:
        raise Rejected("claude_not_found")
    env = {"PATH": bins.path, "HOME": str(bins.home), **dict(bins.extra_env)}
    argv = [bins.claude, "-p", PROMPT, "--cloud", sid, "--output-format", "json"]
    return Plan(wake_id, "cloud_session", f"cloud:{sid}", [Command(argv, env, str(bins.home))])


def _plan_team_launch(wake_id: str, target: Any, bins: Binaries) -> Plan:
    """`team_launch`: payload = a run id and nothing else (wakes carry no content, ADR 0008). The command is a constant:
    `python -m hub_teams run <run_id>` in this node's own repo checkout, which fetches the spec from the hub, claims the run, provisions
    or starts the team on THIS machine and reports each step back. The hub chooses no path, model or command."""
    if not isinstance(target, Mapping) or set(target) != {"run_id"}:
        raise Rejected("bad_target")
    run_id = target["run_id"]
    if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
        raise Rejected("bad_run_id")
    if not bins.repo:
        raise Rejected("node_misconfigured")
    env = {"PATH": bins.path, "HOME": str(bins.home), **dict(bins.extra_env)}
    if bins.machine:
        env["HUB_MACHINE"] = bins.machine
    argv = [
        bins.uv or "uv",
        "run",
        "--directory",
        bins.repo,
        "python",
        "-m",
        "hub_teams",
        "run",
        run_id,
    ]
    return Plan(wake_id, TEAM_LAUNCH, f"team_launch:{run_id}", [Command(argv, env, bins.repo)])


def _plan_resume(wake_id: str, session: str, info: Resolved, bins: Binaries) -> Plan:
    if (
        not bins.claude
    ):  # nothing was found at config time: a clear code, not an OSError at spawn time
        raise Rejected("claude_not_found")
    if info.mcp_config is None:
        raise Rejected("node_misconfigured")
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
    env = {"PATH": bins.path, "HOME": str(bins.home), **dict(bins.extra_env)}
    # CLAUDE_CONFIG_DIR only when the session's config dir is NOT the default ~/.claude: Claude Code keys its Keychain
    # credential entry off the variable being SET, so passing the default explicitly makes it say "Not logged in"
    # (measured on claude 2.1.330). USER/LOGNAME come from extra_env (always present, see Settings.binaries).
    if _resolved(info.config_dir) != _resolved(bins.home / ".claude"):
        env["CLAUDE_CONFIG_DIR"] = str(info.config_dir)
    if bins.repo:
        env["HUB_REPO"] = bins.repo
    if bins.machine:
        env["HUB_MACHINE"] = bins.machine
    # tells the agent-hub plugin hooks (loaded inside this run too): reuse the session's identity, never revoke it
    env["HUB_NODE_RESUME"] = "1"
    return Plan(wake_id, "resume", f"resume:{session}", [Command(argv, env, str(info.cwd))])


def _resolved(p: Path) -> Path:
    try:
        return Path(p).expanduser().resolve()
    except OSError:
        return Path(p)


def exact_target(pane: str) -> str:
    """The tmux `-t` value for a validated pane: `%id` as is; `name:w.p` with the session name
    matched EXACTLY (`=name:w.p`). A bare `name` would prefix-match another session (`agent` ->
    `agent-infra`) and type into the wrong window."""
    return pane if pane.startswith("%") else "=" + pane


def _plan_tmux(wake_id: str, info: Resolved, bins: Binaries) -> Plan:
    if not bins.tmux:
        raise Rejected("tmux_not_found")
    pane = info.tmux_pane  # only the pane recorded for THIS session, never one from the hub
    if pane is None:
        raise Rejected("no_pane")
    if not isinstance(pane, str) or not PANE.fullmatch(pane):
        raise Rejected("bad_pane")
    # no fixed command: what is typed is built after the pane was looked at (type_command)
    sock = info.tmux_socket
    key = f"tmux:{pane}" + (
        f"@{sock}" if sock else ""
    )  # the same pane id in two servers is two panes
    return Plan(wake_id, "tmux", key, [], precheck_pane=pane, socket=sock)


def on_server(socket: str | None) -> list[str]:
    """The options that make a tmux command go to the server of that socket, and no other."""
    return ["-S", socket] if socket else []


def type_command(pane: str, bins: Binaries, looked_at: float, socket: str | None = None) -> Command:
    """The constant line, pasted and submitted only if no key arrived since `looked_at` (hub_teams.typeonce)."""
    return Command(
        typeonce.send_argv(
            bins.tmux or "", exact_target(pane), TMUX_TEXT, looked_at, on_server(socket)
        ),
        {"PATH": bins.path, "HOME": str(bins.home), **dict(bins.extra_env)},
    )


def capture_pane_command(pane: str, bins: Binaries, socket: str | None = None) -> Command:
    """The visible screen of `pane`, with attributes (faint placeholder text is told from typed text)."""
    return Command(
        typeonce.capture_argv(bins.tmux or "", exact_target(pane), on_server(socket)),
        {"PATH": bins.path, "HOME": str(bins.home), **dict(bins.extra_env)},
    )


def list_panes_command(bins: Binaries, socket: str | None = None) -> Command:
    return Command(
        [
            bins.tmux,
            *on_server(socket),
            "list-panes",
            "-a",
            "-F",
            "#{pane_id} #{session_name}:#{window_index}.#{pane_index}",
        ],
        {"PATH": bins.path, "HOME": str(bins.home), **dict(bins.extra_env)},
    )
