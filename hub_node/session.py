"""What this machine knows about a session it may resume, and the MCP config the node writes.

The hub only names a session id. Everything else comes from a record the Claude Code plugin's
SessionStart hook wrote on THIS machine (`<session_dir>/<session-id>.session.json`: session_id,
cwd, config_dir, optionally token_file), so a compromised hub or a hostile agent cannot point the
node at a directory or a file of its choosing. The record, the session directory and the token file
are all checked: regular files (no symlinks), owned by this user, no group/other access.

The record also carries the session's `agent_id` (the request must name the same agent, else
`agent_mismatch`) and `tmux_pane` ($TMUX_PANE at SessionStart): a tmux wake types only into that
pane. A session without a record is unknown: hub-supplied cwd/config_dir hints are ignored.

The MCP config passed to `claude --mcp-config` is built here, never taken from a request: one server
named `hub` (hub_channel over stdio) whose environment is the hub URL and that session's token file.
"""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from hub_node.actions import AGENT_ID, PANE, SESSION_ID, Rejected, Resolved, _dir, _inside
from hub_node.config import Settings

MAX_RECORD_BYTES = 16 * 1024


def _private_file(path: Path) -> str:
    """Contents of a regular file we own with no group/other access; Rejected otherwise."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        raise Rejected("unknown_session") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise Rejected("bad_session_record")
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            raise Rejected("bad_session_record")
        with os.fdopen(fd, "r", closefd=False) as f:
            return f.read(MAX_RECORD_BYTES + 1)
    finally:
        os.close(fd)


def _tmux_socket(value: Any) -> str | None:
    """The socket the record names for its pane: only a tmux socket of this user (`.../tmux-<uid>/<name>`). None = an older
    record, the default server. One that is not there (a server that ended, or lost its file) is tried again."""
    if value is None:
        return None
    if (
        not isinstance(value, str)
        or len(value) > 103
        or not value.startswith("/")
        or ".." in value.split("/")
        or Path(value).parent.name != f"tmux-{os.getuid()}"
    ):
        raise Rejected("bad_session_record")
    try:
        st = os.stat(value)
    except OSError:
        raise Rejected("pane_no_server") from None
    if not stat.S_ISSOCK(st.st_mode) or st.st_uid != os.getuid():
        raise Rejected("bad_session_record")
    return value


def _private_dir(path: Path, code: str) -> None:
    try:
        st = path.lstat()
    except OSError:
        raise Rejected(code) from None
    if not stat.S_ISDIR(st.st_mode) or st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise Rejected(code)
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        raise Rejected(code)


def _token_file(session_dir: Path, session_id: str, recorded: Any) -> Path:
    raw = (
        recorded
        if isinstance(recorded, str) and recorded
        else str(session_dir / f"{session_id}.token")
    )
    p = Path(raw).resolve()
    if not _inside(p, session_dir.resolve()):
        raise Rejected("bad_token_file")
    _private_file(
        p
    )  # exists, regular, owned by us, 0600-ish (content is not read into memory here)
    return p


class SessionResolver:
    """Callable used by actions.plan: (session_id, target, action) -> Resolved."""

    def __init__(self, settings: Settings) -> None:
        self.s = settings

    def __call__(
        self, session_id: str, target: Mapping[str, Any], action: str = "resume"
    ) -> Resolved:
        if not SESSION_ID.fullmatch(session_id):
            raise Rejected("bad_session_id")
        home = self.s.home.resolve()
        session_dir = self.s.session_dir
        _private_dir(session_dir, "bad_session_dir")
        record_path = session_dir / f"{session_id}.session.json"
        text = _private_file(record_path)
        if len(text) > MAX_RECORD_BYTES:
            raise Rejected("bad_session_record")
        try:
            rec = json.loads(text)
        except ValueError:
            raise Rejected("bad_session_record") from None
        if not isinstance(rec, dict) or str(rec.get("session_id", "")).lower() != session_id:
            raise Rejected("bad_session_record")
        agent_id = rec.get("agent_id")
        if not isinstance(agent_id, str) or not AGENT_ID.fullmatch(agent_id):
            raise Rejected("bad_session_record")
        cwd = _dir(rec.get("cwd"), home, "bad_cwd")
        config_dir = _dir(rec.get("config_dir"), home, "bad_config_dir")
        if action == "tmux":
            pane = rec.get("tmux_pane")
            if pane is not None and not (isinstance(pane, str) and PANE.fullmatch(pane)):
                raise Rejected("bad_pane")
            return Resolved(
                cwd, config_dir, agent_id, None, pane, _tmux_socket(rec.get("tmux_socket"))
            )
        token = _token_file(session_dir, session_id, rec.get("token_file"))
        return Resolved(cwd, config_dir, agent_id, self.write_mcp_config(session_id, token))

    # ---- the config the node writes ---------------------------------------------------------
    def write_mcp_config(self, session_id: str, token_file: Path) -> Path:
        s = self.s
        if not s.uv or not s.repo.is_dir():
            raise Rejected("node_misconfigured")
        s.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(s.state_dir, 0o700)
        mcp_dir = s.state_dir / "mcp"
        mcp_dir.mkdir(mode=0o700, exist_ok=True)
        os.chmod(mcp_dir, 0o700)
        config = {
            "mcpServers": {
                "hub": {
                    "command": s.uv,
                    "args": [
                        "run",
                        "--frozen",
                        "--no-dev",
                        "--project",
                        str(s.repo),
                        "python",
                        "-m",
                        "hub_channel",
                    ],
                    "env": {"HUB_URL": s.hub_url, "HUB_TOKEN_FILE": str(token_file)},
                }
            }
        }
        path = mcp_dir / f"{session_id}.json"
        tmp = path.with_name(path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(config, f)
            os.replace(tmp, path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        return path
