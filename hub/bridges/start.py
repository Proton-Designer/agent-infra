"""Start the email bridge from the hub lifespan (off unless HUB_EMAIL_BRIDGE=1)."""

from __future__ import annotations

import asyncio
import logging
import os
import stat
from pathlib import Path
from typing import Any

from hub.bridges.email_bridge import EmailBridge, EmailSettings
from hub.bridges.gmail import GoogleGmail
from hub.limits import get_limits

log = logging.getLogger("hub.bridge.email")


def token_file_ok(path: Path) -> bool:
    """The Gmail token is a refresh token: regular file, not a symlink, ours, mode 0600 (O_NOFOLLOW + fstat)."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return False
    try:
        st = os.fstat(fd)
        return (
            stat.S_ISREG(st.st_mode)
            and not st.st_mode & (stat.S_IRWXG | stat.S_IRWXO)
            and st.st_uid == os.getuid()
        )
    finally:
        os.close(fd)


def start_email_bridge(app: Any) -> asyncio.Task[None] | None:
    env = dict(os.environ)
    if env.get("HUB_EMAIL_BRIDGE") != "1":
        return None
    s = EmailSettings.from_env(env)
    token = Path(
        env.get("HUB_GMAIL_TOKEN_FILE") or "~/.config/agent-infra/gmail-token.json"
    ).expanduser()
    if not s.allowed_address or not s.hub_address or not token_file_ok(token):
        log.error(
            "email bridge not started: set HUB_EMAIL_ALLOWED_ADDRESS, HUB_EMAIL_HUB_ADDRESS and create the Gmail token (NU-10; it must be a 0600 file you own, not a symlink)"
        )
        return None
    bridge = EmailBridge(app.state.db, GoogleGmail(token), s, get_limits(app.state), app.state)
    app.state.email_bridge = bridge
    return asyncio.create_task(bridge.run(app.state.notifier))
