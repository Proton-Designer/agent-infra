"""mini-worker settings (environment only) and where its secrets come from."""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

AGENT_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
KEYCHAIN_SERVICE = "agent-hub-worker"
KEYCHAIN_API_SERVICE = "agent-hub-worker-anthropic"


# Variables that switch the CLI's auth method, provider or endpoint: all blanked in subscription mode (measured
# on claude 2.1.330: CLAUDE_CODE_OAUTH_TOKEN -> another account's credit, USE_BEDROCK/USE_VERTEX -> third-party
# billing; ANTHROPIC_BASE_URL would send the subscription token elsewhere).
SUBSCRIPTION_BLANKED = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "ANTHROPIC_BASE_URL",
)


class ConfigError(Exception):
    pass


def check_url(url: str, name: str) -> str:
    u = urlsplit(url)
    host = (u.hostname or "").lower()
    if u.scheme == "https" or (u.scheme == "http" and host in ("127.0.0.1", "localhost", "::1")):
        return url.rstrip("/")
    raise ConfigError(
        f"{name} must be https, or http on a loopback host (a token is sent in a header)"
    )


@dataclass(frozen=True)
class Settings:
    agent_id: str = "mini-worker"
    hub_url: str = "http://127.0.0.1:8700"
    brain_url: str = "http://127.0.0.1:8710/mcp"
    brain_domains: tuple[
        str, ...
    ] = ()  # the worker's brain:read:<domain> grants; empty = NO brain tools
    allowed_senders: tuple[
        str, ...
    ] = ()  # empty = any local/owner poster (the hub already gates posting)
    token: str = ""  # HUB_WORKER_TOKEN
    token_file: str = ""  # HUB_WORKER_TOKEN_FILE
    model: str = ""
    max_turns: int = 12
    max_budget_usd: float = 0.50
    task_timeout_s: float = 900.0
    max_tasks_per_hour: int = 20
    max_usd_per_day: float = 5.0
    max_runs_per_day: int = (
        30  # agent runs in the last 24 h, persisted (the subscription credit's brake)
    )
    auth_mode: str = (
        "subscription"  # subscription = the logged-in Claude Code config; api_key = a Console key
    )
    state_file: str = ""  # run ledger; default <cwd parent>/worker-runs.json
    max_spec_chars: int = 8000
    wait_s: float = 45.0
    allow_read_note: bool = (
        False  # brain read_note puts private note content in the model's context
    )
    config_dir: str = ""  # CLAUDE_CONFIG_DIR for the agent (ADR 0009)
    cwd: Path = field(
        default_factory=lambda: Path("~/.local/state/agent-hub/worker-cwd").expanduser()
    )
    api_key_env: dict[str, str] = field(
        default_factory=dict
    )  # ANTHROPIC_API_KEY etc. for the child only


def ledger_path(s: Settings) -> Path:
    return Path(s.state_file).expanduser() if s.state_file else s.cwd.parent / "worker-runs.json"


def _ids(raw: str) -> tuple[str, ...]:
    items = tuple(x.strip() for x in raw.split(",") if x.strip())
    for x in items:
        if not AGENT_ID.match(x):
            raise ConfigError("domain/agent lists must be comma separated ids")
    return items


def _auth_mode(raw: str) -> str:
    mode = raw.strip().lower()
    if mode not in ("subscription", "api_key"):
        raise ConfigError("HUB_WORKER_AUTH must be subscription or api_key")
    return mode


def from_env(env: Mapping[str, str] | None = None) -> Settings:
    e = dict(os.environ if env is None else env)
    agent_id = e.get("HUB_WORKER_ID", "mini-worker")
    if not AGENT_ID.match(agent_id):
        raise ConfigError("HUB_WORKER_ID must look like an agent id")
    brain = e.get("HUB_WORKER_BRAIN_URL", "http://127.0.0.1:8710/mcp")
    return Settings(
        agent_id=agent_id,
        hub_url=check_url(e.get("HUB_URL", "http://127.0.0.1:8700"), "HUB_URL"),
        brain_url=check_url(brain, "HUB_WORKER_BRAIN_URL") if brain else "",
        token=e.get("HUB_WORKER_TOKEN", ""),
        token_file=e.get("HUB_WORKER_TOKEN_FILE", ""),
        model=e.get("HUB_WORKER_MODEL", ""),
        max_turns=int(e.get("HUB_WORKER_MAX_TURNS", "12")),
        max_budget_usd=float(e.get("HUB_WORKER_MAX_BUDGET_USD", "0.50")),
        task_timeout_s=float(e.get("HUB_WORKER_TASK_TIMEOUT_S", "900")),
        max_tasks_per_hour=int(e.get("HUB_WORKER_MAX_TASKS_PER_HOUR", "20")),
        max_usd_per_day=float(e.get("HUB_WORKER_MAX_USD_PER_DAY", "5.0")),
        max_runs_per_day=int(e.get("HUB_WORKER_MAX_RUNS_PER_DAY", "30")),
        auth_mode=_auth_mode(e.get("HUB_WORKER_AUTH", "subscription")),
        state_file=e.get("HUB_WORKER_STATE_FILE", ""),
        brain_domains=_ids(e.get("HUB_WORKER_BRAIN_DOMAINS", "")),
        allowed_senders=_ids(e.get("HUB_WORKER_ALLOWED_SENDERS", "")),
        allow_read_note=e.get("HUB_WORKER_ALLOW_READ_NOTE", "") in ("1", "true"),
        config_dir=e.get("HUB_WORKER_CLAUDE_CONFIG_DIR", ""),
        cwd=Path(e.get("HUB_WORKER_CWD") or "~/.local/state/agent-hub/worker-cwd").expanduser(),
    )


def read_secret_file(path: str | Path) -> str | None:
    """None if absent. O_NOFOLLOW + fstat: refuses a symlink, a file readable by group/other, or one
    owned by someone else. Error text carries no path."""
    p = Path(path).expanduser()
    try:
        fd = os.open(p, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return None
    except OSError as e:
        raise ConfigError("secret file cannot be opened safely") from e
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise ConfigError("secret file must be a regular file with mode 0600")
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            raise ConfigError("secret file is not owned by the current user")
        with os.fdopen(fd, "r", closefd=False) as f:
            return f.read().strip() or None
    finally:
        os.close(fd)


def keychain(service: str, account: str) -> str | None:
    if sys.platform != "darwin" or shutil.which("security") is None:
        return None
    res = subprocess.run(
        ["security", "find-generic-password", "-a", account, "-s", service, "-w"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    return (res.stdout.strip() or None) if res.returncode == 0 else None


def resolve_token(s: Settings) -> str | None:
    """HUB_WORKER_TOKEN, else HUB_WORKER_TOKEN_FILE, else Keychain item agent-hub-worker."""
    if s.token:
        return s.token.strip()
    if s.token_file:
        return read_secret_file(s.token_file)
    return keychain(KEYCHAIN_SERVICE, s.agent_id)


def resolve_api_env(s: Settings) -> dict[str, str]:
    """Env for the agent child ONLY. Never the hub token.

    subscription (default): NO API key. The child must use the logged-in Claude Code config (the subscription's
    Agent SDK credit), so ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN are blanked even if the parent has them, and a
    Keychain key is not even read. CLAUDE_CONFIG_DIR is set only when HUB_WORKER_CLAUDE_CONFIG_DIR is a NON-default directory.
    api_key: ANTHROPIC_API_KEY from the environment or the Keychain item agent-hub-worker-anthropic."""
    out: dict[str, str] = {"HUB_WORKER_TOKEN": ""}  # the CLI child must not inherit the hub token
    if s.auth_mode == "subscription":
        for name in SUBSCRIPTION_BLANKED:
            out[name] = ""
    else:
        key = os.environ.get("ANTHROPIC_API_KEY") or keychain(KEYCHAIN_API_SERVICE, s.agent_id)
        if key:
            out["ANTHROPIC_API_KEY"] = key
    # Claude Code finds its Keychain login by USER, and keys that entry off CLAUDE_CONFIG_DIR being SET: so make sure
    # USER/LOGNAME exist (a launchd job may lack them) and never pass the DEFAULT ~/.claude explicitly (both measured
    # on claude 2.1.330: "Not logged in" otherwise).
    user = os.environ.get("USER") or _login_name()
    if user and not os.environ.get("USER"):
        out["USER"] = user
    if user and not os.environ.get("LOGNAME"):
        out["LOGNAME"] = user
    if s.config_dir:
        d = Path(s.config_dir).expanduser()
        if d.resolve() != (Path.home() / ".claude").resolve():
            out["CLAUDE_CONFIG_DIR"] = str(d)
    return out


def _login_name() -> str:
    try:
        import pwd

        return pwd.getpwuid(os.getuid()).pw_name
    except (ImportError, KeyError):
        return ""


class CachedToken:
    """The hub token, read once (Keychain/file) and cached; `refresh()` re-reads it (after a 401).
    The blocking `security` call is never made per request."""

    def __init__(self, settings: Settings) -> None:
        self._s = settings
        self._tok = resolve_token(settings)

    def get(self) -> str | None:
        return self._tok

    def refresh(self) -> None:
        self._tok = resolve_token(self._s)
