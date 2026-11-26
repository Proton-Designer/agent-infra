"""Settings from the environment (never from message content)."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,100}$")


def check_hub_url(url: str) -> str:
    """The token travels in an Authorization header: plain http is only acceptable on loopback."""
    u = urlsplit(url)
    host = (u.hostname or "").lower()
    if u.scheme == "https" or (u.scheme == "http" and host in ("127.0.0.1", "localhost", "::1")):
        return url
    raise ValueError(
        "HUB_URL must be https, or http on a loopback host (the token is sent in a header)"
    )


def _default_session_dir() -> Path:
    return Path(
        os.environ.get("HUB_SESSION_DIR") or "~/.local/state/agent-hub/sessions"
    ).expanduser()


@dataclass(frozen=True)
class Settings:
    hub_url: str = (
        "http://127.0.0.1:8700"  # base URL; /mcp is appended (Tailscale: https://mini.../hub)
    )
    token: str = ""  # HUB_TOKEN (explicit override)
    token_file: str = ""  # HUB_TOKEN_FILE (explicit override)
    session_id: str = ""  # CLAUDE_CODE_SESSION_ID
    session_dir: Path = field(default_factory=_default_session_dir)
    push: bool = False  # HUB_CHANNEL_PUSH=1: declare claude/channel and push DMs/mentions
    comms_format: str = ""  # HUB_COMMS_FORMAT=compact|full; empty = follow the hub (TASK-225)
    wait_s: float = 45.0  # long-poll window (hub caps it at 50)
    token_wait_s: float = 20.0  # how long tools/list waits for the SessionStart hook's token file
    max_pushes_per_min: int = 20
    channel_name: str = "hub"
    ctx_interval_s: float = (
        30.0  # HUB_CHANNEL_CTX_S: how often the session reports its own context use (0 = never)
    )
    claude_pid: int = field(default_factory=os.getppid)  # the Claude Code process that spawned us

    @property
    def base_url(self) -> str:
        base = self.hub_url.rstrip("/")
        return base[: -len("/mcp")] if base.endswith("/mcp") else base

    @property
    def mcp_url(self) -> str:
        base = self.hub_url.rstrip("/")
        return base if base.endswith("/mcp") else base + "/mcp"

    def pid_token_path(self) -> Path:
        """Written by the SessionStart hook; survives /clear, where the session id changes but the
        Claude process (our parent, and the hook's parent) does not."""
        return self.session_dir / f"pid-{self.claude_pid}.token"

    def session_token_path(self) -> Path | None:
        if not SESSION_ID_RE.match(self.session_id or ""):
            return None
        return self.session_dir / f"{self.session_id}.token"


def from_env(env: dict[str, str] | None = None) -> Settings:
    e = dict(os.environ if env is None else env)
    return Settings(
        hub_url=check_hub_url(e.get("HUB_URL", "http://127.0.0.1:8700")),
        token=e.get("HUB_TOKEN", ""),
        comms_format=e.get("HUB_COMMS_FORMAT", "").strip().lower(),
        token_file=e.get("HUB_TOKEN_FILE", ""),
        session_id=e.get("CLAUDE_CODE_SESSION_ID", ""),
        session_dir=Path(
            e.get("HUB_SESSION_DIR") or "~/.local/state/agent-hub/sessions"
        ).expanduser(),
        push=e.get("HUB_CHANNEL_PUSH", "") in ("1", "true", "yes"),
        wait_s=float(e.get("HUB_CHANNEL_WAIT_S", "45")),
        token_wait_s=float(e.get("HUB_CHANNEL_TOKEN_WAIT_S", "20")),
        max_pushes_per_min=int(e.get("HUB_CHANNEL_MAX_PUSHES_PER_MIN", "20")),
        channel_name=e.get("HUB_CHANNEL_NAME", "hub"),
        ctx_interval_s=float(e.get("HUB_CHANNEL_CTX_S", "30")),
        claude_pid=int(e.get("HUB_CLAUDE_PID") or os.getppid()),
    )
