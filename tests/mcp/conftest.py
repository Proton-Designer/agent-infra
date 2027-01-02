"""In-process MCP harness: the real app (real tokens, real auth) + McpHub mounted at /mcp, driven
by the official SDK client over an ASGI transport. No network."""

from __future__ import annotations

import contextlib
import functools
import inspect
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import httpx2
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

from hub.agents.service import create_permanent
from hub.app import create_app
from hub.auth import scopes as sc
from hub.config import Settings

URL = "http://127.0.0.1:8700/mcp"


@dataclass
class Env:
    app: Any
    tokens: dict[str, str] = field(default_factory=dict)

    async def agent(self, id: str, kind: str = "claude_code", tier: str = "local") -> str:
        scopes = sorted(
            sc.TIER_MAX_SCOPES[tier] - {"agents:spawn"} - sc.BY_OWNER_ONLY
        )  # as `agent create`
        made = await create_permanent(
            self.app.state.db, None, id=id, kind=kind, tier=tier, scopes=scopes
        )
        self.tokens[id] = made.token
        return made.token

    @contextlib.asynccontextmanager
    async def session(
        self, who: str, token: str | None = None, extra: dict[str, str] | None = None
    ) -> AsyncIterator[ClientSession]:
        headers = {"authorization": f"Bearer {token or self.tokens[who]}", **(extra or {})}
        http = httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=self.app), base_url="http://127.0.0.1:8700",
            headers=headers,
        )  # fmt: skip
        async with http:
            async with streamable_http_client(URL, http_client=http) as (r, w):
                async with ClientSession(r, w) as s:
                    await s.initialize()
                    yield s


def parse(res: Any) -> Any:
    """CallToolResult -> parsed JSON (or the error text)."""
    text = res.content[0].text if res.content else ""
    try:
        return json.loads(text)
    except ValueError:
        return text


@contextlib.asynccontextmanager
async def open_env(tmp_path, allowed_hosts: str = "") -> AsyncIterator[Env]:
    """The real app (create_app mounts /mcp and starts the MCP session managers in its lifespan)."""
    hosts = [h.strip() for h in allowed_hosts.split(",") if h.strip()]
    app = create_app(Settings(db_path=str(tmp_path / "hub.db"), mcp_allowed_hosts=hosts))
    async with app.router.lifespan_context(app):
        yield Env(app)


def with_env(fn):
    """Run the test body inside the app + MCP lifespans, in the test's own task (the SDK's task
    groups must be entered and exited by the same task, which async fixtures can't guarantee)."""

    @functools.wraps(fn)
    async def wrapper(tmp_path):
        async with open_env(tmp_path) as env:
            await fn(env)

    wrapper.__signature__ = inspect.signature(lambda tmp_path: None)  # type: ignore[attr-defined]
    return wrapper
