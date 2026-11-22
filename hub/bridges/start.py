"""Start the email bridge from the hub lifespan (off unless HUB_EMAIL_BRIDGE=1)."""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from typing import Any

from hub.bridges.email_bridge import EmailBridge, EmailSettings
from hub.bridges.gmail import GoogleGmail
from hub.limits import get_limits

log = logging.getLogger("hub.bridge.email")


def start_email_bridge(app: Any) -> asyncio.Task[None] | None:
    env = dict(os.environ)
    if env.get("HUB_EMAIL_BRIDGE") != "1":
        return None
    s = EmailSettings.from_env(env)
    token = Path(
        env.get("HUB_GMAIL_TOKEN_FILE") or "~/.config/agent-infra/gmail-token.json"
    ).expanduser()
    if not s.allowed_address or not s.hub_address or not token.is_file():
        log.error(
            "email bridge not started: set HUB_EMAIL_ALLOWED_ADDRESS, HUB_EMAIL_HUB_ADDRESS and create the Gmail token (NU-10)"
        )
        return None
    bridge = EmailBridge(app.state.db, GoogleGmail(token), s, get_limits(app.state), app.state)
    app.state.email_bridge = bridge
    return asyncio.create_task(bridge.run(app.state.notifier))
