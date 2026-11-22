"""Where the session's hub token comes from. Never logged, never put in a URL."""

from __future__ import annotations

import os
import stat
from pathlib import Path

from hub_channel.config import Settings


class TokenError(Exception):
    pass


def _check_dir(d: Path) -> None:
    """The directory holding session tokens must be ours and closed to group/other (0700)."""
    try:
        st = d.stat()
    except FileNotFoundError:
        return
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        raise TokenError("token directory is not owned by the current user")
    if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise TokenError("token directory is accessible by others")


def read_token_file(path: str | Path, *, check_parent: bool = False) -> str | None:
    """The token in `path`, or None if it doesn't exist yet. Opens with O_NOFOLLOW and checks the
    OPEN descriptor (no stat-then-read race): refuses a symlink, a file readable by group/other or
    not owned by us. Error texts carry no path: they reach Claude in tool results."""
    p = Path(path).expanduser()
    if check_parent:
        _check_dir(p.parent)
    try:
        fd = os.open(p, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return None
    except OSError as e:  # ELOOP (symlink), EACCES, ...
        raise TokenError("token file cannot be opened safely") from e
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise TokenError("token file is not a regular file")
        if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise TokenError(
                f"token file is readable by others (mode {stat.S_IMODE(st.st_mode):o})"
            )
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            raise TokenError("token file is not owned by the current user")
        with os.fdopen(fd, "r", closefd=False) as f:
            text = f.read().strip()
    finally:
        os.close(fd)
    return text or None


def resolve_token(settings: Settings) -> str | None:
    """HUB_TOKEN, else HUB_TOKEN_FILE, else the SessionStart hook's file for this session id, else its
    file for this Claude process (the id changes on /clear, the process does not)."""
    if settings.token:
        return settings.token.strip()
    if settings.token_file:
        return read_token_file(settings.token_file)
    path = settings.session_token_path()
    token = read_token_file(path, check_parent=True) if path else None
    return token or read_token_file(settings.pid_token_path(), check_parent=True)
