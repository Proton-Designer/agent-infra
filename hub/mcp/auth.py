"""Authenticate an MCP HTTP request with the same token dependency the REST API uses."""

from __future__ import annotations

from typing import Any

from starlette.requests import Request

from hub.agents import chat_keys
from hub.auth.deps import AuthContext, current_agent
from hub.rooms.errors import HubError


def request_of(ctx: Any) -> Request:
    req = ctx.request_context.request
    if req is None:
        raise HubError(401, "no HTTP request context")
    return req


def app_of(ctx: Any) -> Any:
    """The hub's FastAPI app (Starlette overwrites scope["app"] with the inner MCP app)."""
    return request_of(ctx).scope["hub_app"]


def agent_of(ctx: Any) -> AuthContext:
    """The AuthContext the endpoint stamped on the ASGI scope (never from tool arguments)."""
    auth = request_of(ctx).scope.get("hub_auth")
    if auth is None:
        raise HubError(401, "unauthenticated")
    # CHAT-KEYS: inside one call made with a valid agent_key, the child (hub/mcp/keyed.py checked it against this very token)
    return chat_keys.acting.get() or auth


async def authenticate(scope: dict[str, Any]) -> AuthContext:
    """Bearer token -> AuthContext, with the failed-auth limiter and audit of `current_agent`."""
    request = Request(scope)
    return await current_agent(request, request.app.state.db)
