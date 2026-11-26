"""hub_node settings (environment only) and the machine launcher token source.

The token is the machine launcher agent's hub token (scope agents:spawn). It lives in the macOS
Keychain (item `agent-hub-node`, account = machine name), or in a 0600 file owned by the user
(HUB_NODE_TOKEN_FILE), or in HUB_NODE_TOKEN for tests. It is never logged, never put in a URL,
and never passed to child processes.
"""

from __future__ import annotations

import ipaddress
import os
import re
import shutil
import stat
import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from hub_node.actions import Binaries

MACHINE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
KEYCHAIN_SERVICE = "agent-hub-node"
DEFAULT_CHILD_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"


class ConfigError(Exception):
    pass


class TokenError(Exception):
    pass


@dataclass(frozen=True)
class Settings:
    hub_url: str = "http://127.0.0.1:8700"
    machine: str = ""
    token: str = ""  # HUB_NODE_TOKEN (tests / explicit override)
    token_file: str = ""  # HUB_NODE_TOKEN_FILE
    claude: str = ""
    tmux: str = ""
    home: Path = field(default_factory=Path.home)
    child_path: str = DEFAULT_CHILD_PATH
    action_timeout_s: float = 600.0  # a resumed claude run
    tmux_timeout_s: float = 10.0
    max_budget_usd: float = 0.50  # claude --max-budget-usd per resumed run
    debug_output_file: str = (
        ""  # HUB_NODE_DEBUG_OUTPUT_FILE: keep the tail of a FAILED resume's output here (off)
    )
    max_pending: int = 20  # queued + running wakes; more are answered `busy` at once
    session_dir: Path = field(
        default_factory=lambda: Path.home() / ".local/state/agent-hub/sessions"
    )
    state_dir: Path = field(default_factory=lambda: Path.home() / ".local/state/agent-hub/node")
    repo: Path = field(default_factory=Path.cwd)  # where hub_channel runs from (uv --project)
    uv: str = ""
    heartbeat_s: float = 30.0
    max_concurrent: int = 2
    min_resume_interval_s: float = 30.0  # per session, on top of the hub's own limits
    min_tmux_interval_s: float = 5.0  # per pane
    codex_token_file: str = (
        ""  # HUB_NODE_CODEX_TOKEN_FILE: the app-server's --ws-token-file capability token, 0600
    )
    codex_timeout_s: float = 10.0

    @property
    def agent_id(self) -> str:
        return f"node-{self.machine}"

    @property
    def ws_url(self) -> str:
        u = urlparse(self.hub_url)
        scheme = "wss" if u.scheme == "https" else "ws"
        return f"{scheme}://{u.netloc}{u.path.rstrip('/')}/v1/ws"

    @property
    def binaries(self) -> Binaries:
        env = {k: os.environ[k] for k in ("LANG", "TMPDIR") if k in os.environ}
        user = (
            login_name()
        )  # a launchd agent may not have USER: without it claude cannot find its Keychain login
        if user:
            env["USER"] = user
            env["LOGNAME"] = os.environ.get("LOGNAME") or user
        return Binaries(
            self.claude,
            self.tmux,
            self.child_path,
            self.home.resolve(),
            self.max_budget_usd,
            tuple(sorted(env.items())),
            str(self.repo),
            self.machine,
            str(self.uv),
        )


def login_name() -> str:
    """The account this process runs as: $USER, else the passwd entry (never empty on a real login)."""
    name = os.environ.get("USER")
    if name:
        return name
    try:
        import pwd

        return pwd.getpwuid(os.getuid()).pw_name
    except (ImportError, KeyError):
        return ""


def find_claude(env: Mapping[str, str], home: Path) -> str:
    """HUB_NODE_CLAUDE, else `claude` on PATH, else the official installer's ~/.local/bin/claude."""
    explicit = env.get("HUB_NODE_CLAUDE")
    if explicit:
        return explicit
    found = shutil.which("claude")
    if found:
        return found
    cand = home / ".local" / "bin" / "claude"
    return str(cand) if cand.is_file() and os.access(cand, os.X_OK) else ""


def _loopback(host: str | None) -> bool:
    if host == "localhost":
        return True
    try:
        return host is not None and ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def validate(s: Settings) -> Settings:
    if not MACHINE.fullmatch(s.machine):
        raise ConfigError("HUB_NODE_MACHINE must be a short lowercase name like 'mini'")
    u = urlparse(s.hub_url)
    if u.scheme not in ("http", "https") or not u.netloc:
        raise ConfigError("HUB_NODE_URL must be an http(s) URL")
    if u.scheme == "http" and not _loopback(u.hostname):
        raise ConfigError("HUB_NODE_URL must be https unless the hub is on this machine")
    if not 0.01 <= s.max_budget_usd <= 20.0:
        raise ConfigError("HUB_NODE_MAX_BUDGET_USD must be between 0.01 and 20")
    if s.max_pending < 1 or s.tmux_timeout_s <= 0 or s.action_timeout_s <= 0:
        raise ConfigError("pending cap and timeouts must be positive")
    if s.codex_token_file and not os.path.isabs(s.codex_token_file):
        raise ConfigError("HUB_NODE_CODEX_TOKEN_FILE must be an absolute path")
    if s.debug_output_file and not os.path.isabs(s.debug_output_file):
        raise ConfigError("HUB_NODE_DEBUG_OUTPUT_FILE must be an absolute path")
    for name, path in (("claude", s.claude), ("tmux", s.tmux)):
        if path and (not os.path.isabs(path) or not os.access(path, os.X_OK)):
            raise ConfigError(f"HUB_NODE_{name.upper()} must be an absolute path to an executable")
    return s


def from_env(env: Mapping[str, str] | None = None) -> Settings:
    e = dict(os.environ if env is None else env)
    home = Path(e.get("HUB_NODE_HOME") or Path.home())
    s = Settings(
        hub_url=e.get("HUB_NODE_URL", "http://127.0.0.1:8700"),
        machine=e.get("HUB_NODE_MACHINE", ""),
        token=e.get("HUB_NODE_TOKEN", ""),
        token_file=e.get("HUB_NODE_TOKEN_FILE", ""),
        claude=find_claude(e, home),
        tmux=e.get("HUB_NODE_TMUX") or shutil.which("tmux") or "",
        home=home,
        child_path=e.get("HUB_NODE_CHILD_PATH") or f"{home}/.local/bin:{DEFAULT_CHILD_PATH}",
        action_timeout_s=float(e.get("HUB_NODE_ACTION_TIMEOUT_S", "600")),
        tmux_timeout_s=float(e.get("HUB_NODE_TMUX_TIMEOUT_S", "10")),
        max_budget_usd=float(e.get("HUB_NODE_MAX_BUDGET_USD", "0.50")),
        debug_output_file=e.get("HUB_NODE_DEBUG_OUTPUT_FILE", ""),
        codex_token_file=e.get("HUB_NODE_CODEX_TOKEN_FILE", ""),
        codex_timeout_s=float(e.get("HUB_NODE_CODEX_TIMEOUT_S", "10")),
        max_pending=int(e.get("HUB_NODE_MAX_PENDING", "20")),
        session_dir=Path(
            e.get("HUB_NODE_SESSION_DIR") or home / ".local/state/agent-hub/sessions"
        ).expanduser(),
        state_dir=Path(
            e.get("HUB_NODE_STATE_DIR") or home / ".local/state/agent-hub/node"
        ).expanduser(),
        repo=Path(e.get("HUB_NODE_REPO") or Path.cwd()).expanduser(),
        uv=e.get("HUB_NODE_UV") or shutil.which("uv") or "",
    )
    return validate(s)


def read_token_file(path: str | Path) -> str | None:
    """None if absent. Refuses a file readable by group/other or owned by someone else."""
    p = Path(path).expanduser()
    try:
        fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise TokenError("token file cannot be opened safely") from e
    try:
        st = os.fstat(fd)
        if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise TokenError(
                f"token file is readable by others (mode {stat.S_IMODE(st.st_mode):o})"
            )
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            raise TokenError("token file is not owned by the current user")
        with os.fdopen(fd, "r", closefd=False) as f:
            return f.read().strip() or None
    finally:
        os.close(fd)


Runner = Callable[..., Any]


def keychain_token(machine: str, run: Runner = subprocess.run) -> str | None:
    if sys.platform != "darwin" or shutil.which("security") is None:
        return None
    res = run(
        ["security", "find-generic-password", "-a", machine, "-s", KEYCHAIN_SERVICE, "-w"],
        capture_output=True,
        text=True,
    )
    return res.stdout.strip() or None if res.returncode == 0 else None


def resolve_token(s: Settings, run: Runner = subprocess.run) -> str | None:
    """HUB_NODE_TOKEN, else HUB_NODE_TOKEN_FILE, else the Keychain item. None if not set up yet."""
    if s.token:
        return s.token.strip()
    if s.token_file:
        return read_token_file(s.token_file)
    return keychain_token(s.machine, run)
