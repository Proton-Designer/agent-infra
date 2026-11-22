"""What this machine knows about a session it may resume, and the MCP config the node writes.

The hub only names a session id. Everything else comes from a record the Claude Code plugin's
SessionStart hook wrote on THIS machine (`<session_dir>/<session-id>.session.json`: session_id,
cwd, config_dir, optionally token_file), so a compromised hub or a hostile agent cannot point the
node at a directory or a file of its choosing. The record, the session directory and the token file
are all checked: regular files (no symlinks), owned by this user, no group/other access.

Without a record, hub-supplied `cwd` + `config_dir` hints are honoured ONLY under roots configured
on this machine (HUB_NODE_PROJECT_ROOTS / HUB_NODE_CONFIG_ROOTS); the default is to refuse.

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

from hub_node.actions import SESSION_ID, Rejected, Resolved, _dir, _inside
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
    """Callable used by actions.plan: (session_id, target) -> Resolved."""

    def __init__(self, settings: Settings) -> None:
        self.s = settings

    def __call__(self, session_id: str, target: Mapping[str, Any]) -> Resolved:
        if not SESSION_ID.fullmatch(session_id):
            raise Rejected("bad_session_id")
        home = self.s.home.resolve()
        session_dir = self.s.session_dir
        _private_dir(session_dir, "bad_session_dir")
        record_path = session_dir / f"{session_id}.session.json"
        if record_path.exists() or record_path.is_symlink():
            cwd, config_dir, recorded_token = self._from_record(record_path, session_id, home)
        else:
            cwd, config_dir = self._from_hints(target, home)
            recorded_token = None
        token = _token_file(session_dir, session_id, recorded_token)
        return Resolved(cwd, config_dir, self.write_mcp_config(session_id, token))

    def _from_record(self, path: Path, session_id: str, home: Path) -> tuple[Path, Path, Any]:
        text = _private_file(path)
        if len(text) > MAX_RECORD_BYTES:
            raise Rejected("bad_session_record")
        try:
            rec = json.loads(text)
        except ValueError:
            raise Rejected("bad_session_record") from None
        if not isinstance(rec, dict) or str(rec.get("session_id", "")).lower() != session_id:
            raise Rejected("bad_session_record")
        return (
            _dir(rec.get("cwd"), home, "bad_cwd"),
            _dir(rec.get("config_dir"), home, "bad_config_dir"),
            rec.get("token_file"),
        )

    def _from_hints(self, target: Mapping[str, Any], home: Path) -> tuple[Path, Path]:
        if "cwd" not in target or "config_dir" not in target:
            raise Rejected("unknown_session")
        cwd = _dir(target["cwd"], home, "bad_cwd")
        config_dir = _dir(target["config_dir"], home, "bad_config_dir")
        if not any(_inside(cwd, r.resolve()) for r in self.s.project_roots):
            raise Rejected("cwd_not_allowed")
        if not any(
            _inside(config_dir, r.resolve()) or config_dir == r.resolve()
            for r in self.s.config_roots
        ):
            raise Rejected("config_dir_not_allowed")
        return cwd, config_dir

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
