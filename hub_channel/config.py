"""Settings from the environment (never from message content)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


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
    wait_s: float = 45.0  # long-poll window (hub caps it at 50)
    token_wait_s: float = 20.0  # how long tools/list waits for the SessionStart hook's token file
    max_pushes_per_min: int = 20
    channel_name: str = "hub"
    claude_pid: int = field(default_factory=os.getppid)  # the Claude Code process that spawned us

    @property
    def mcp_url(self) -> str:
        base = self.hub_url.rstrip("/")
        return base if base.endswith("/mcp") else base + "/mcp"

    def pid_token_path(self) -> Path:
        """Written by the SessionStart hook; survives /clear, where the session id changes but the
        Claude process (our parent, and the hook's parent) does not."""
        return self.session_dir / f"pid-{self.claude_pid}.token"

    def session_token_path(self) -> Path | None:
        if not self.session_id or "/" in self.session_id or self.session_id.startswith("."):
            return None
        return self.session_dir / f"{self.session_id}.token"


def from_env(env: dict[str, str] | None = None) -> Settings:
    e = dict(os.environ if env is None else env)
    return Settings(
        hub_url=e.get("HUB_URL", "http://127.0.0.1:8700"),
        token=e.get("HUB_TOKEN", ""),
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
        claude_pid=int(e.get("HUB_CLAUDE_PID") or os.getppid()),
    )
