"""Where the session's hub token comes from. Never logged, never put in a URL."""

from __future__ import annotations

import os
import stat
from pathlib import Path

from hub_channel.config import Settings


class TokenError(Exception):
    pass


def read_token_file(path: str | Path) -> str | None:
    """The token in `path`, or None if it doesn't exist yet. Refuses a file that is readable by
    group/other or not owned by us: a leaked session token is a leaked identity."""
    p = Path(path).expanduser()
    try:
        st = p.stat()
    except FileNotFoundError:
        return None
    if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise TokenError(
            f"{p} is readable by others (mode {stat.S_IMODE(st.st_mode):o}); chmod 600 or re-run the SessionStart hook"
        )
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        raise TokenError(f"{p} is not owned by the current user")
    text = p.read_text().strip()
    return text or None


def resolve_token(settings: Settings) -> str | None:
    """HUB_TOKEN, else HUB_TOKEN_FILE, else the SessionStart hook's file for this session id, else its
    file for this Claude process (the id changes on /clear, the process does not)."""
    if settings.token:
        return settings.token.strip()
    if settings.token_file:
        return read_token_file(settings.token_file)
    path = settings.session_token_path()
    token = read_token_file(path) if path else None
    return token or read_token_file(settings.pid_token_path())
