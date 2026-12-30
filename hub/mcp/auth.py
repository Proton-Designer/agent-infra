"""Authenticate an MCP HTTP request with the same token dependency the REST API uses."""

from __future__ import annotations

from typing import Any

from starlette.requests import Request

from hub.agents import personas
from hub.auth.deps import AuthContext, current_agent
from hub.db.conn import Database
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
    # CHAT-PERSONAS: inside one call that named a persona, that child (hub/mcp/keyed.py checked it against this very token)
    return personas.acting.get() or auth


async def still_in(ctx: Any, db: Database) -> None:
    """For a call that waits: it may outlive its right. The sign-in was ended, or the owner retired this way in of the persona
    (hub/oauth/slots.py `finish_move`) meanwhile: what arrives after that is not for this chat, and must not be marked read by it."""
    door, who = request_of(ctx).scope["hub_auth"], agent_of(ctx)
    if not await db.fetchone(
        "SELECT 1 FROM tokens t JOIN agents a ON a.id=t.agent_id WHERE t.id=? AND t.revoked_at IS NULL AND a.revoked_at IS NULL",
        (door.token_id,),
    ):
        raise HubError(401, "this sign-in was ended while the call was waiting")
    if who.agent_id != door.agent_id:
        try:
            await personas.resolve(db, door, who.agent_id)
        except personas.PersonaError as e:
            raise HubError(e.status, e.message) from None


async def authenticate(scope: dict[str, Any]) -> AuthContext:
    """Bearer token -> AuthContext, with the failed-auth limiter and audit of `current_agent`."""
    request = Request(scope)
    return await current_agent(request, request.app.state.db)
