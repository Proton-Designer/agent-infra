"""Start the bridges from the hub lifespan: the email bridge (off unless HUB_EMAIL_BRIDGE=1) and the
Slack doorbell (off unless HUB_SLACK_DOORBELL_ENABLED=1). One task is returned; cancelling it stops both."""

from __future__ import annotations

import asyncio
import logging
import os
import stat
from pathlib import Path
from typing import Any

from hub import alive
from hub.bridges.email_bridge import EmailBridge, EmailSettings
from hub.bridges.gmail import GoogleGmail
from hub.bridges.slack_bridge import start_slack_bridge
from hub.bridges.slack_doorbell import start_slack_doorbell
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


def _start_email(app: Any) -> asyncio.Task[None] | None:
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
    return alive.start("e-mail bridge", 600, bridge.run(app.state.notifier))


async def _supervise(tasks: list[asyncio.Task[None]]) -> None:
    try:
        await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def start_email_bridge(app: Any) -> asyncio.Task[None] | None:
    """Start every enabled bridge; None when none is enabled."""
    # the two-way Slack bridge REPLACES the content-free doorbell (never both)
    bridge = start_slack_bridge(app)
    slack = bridge if bridge is not None else start_slack_doorbell(app)
    if bridge is not None and os.environ.get("HUB_SLACK_DOORBELL_ENABLED", "").lower() in (
        "1",
        "true",
        "yes",
    ):
        log.info("slack bridge is on: the content-free Slack doorbell is not started")
    tasks = [t for t in (_start_email(app), slack) if t is not None]
    if not tasks:
        return None
    return tasks[0] if len(tasks) == 1 else asyncio.create_task(_supervise(tasks))
