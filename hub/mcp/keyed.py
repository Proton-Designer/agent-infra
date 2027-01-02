"""CHAT-PERSONAS: the one place a tool call can become a persona of its connector (hub/agents/personas.py).

The reduced (connector) tool set is registered through `keyed`, which adds the optional `persona` argument (advertised only
with the flag on, accepted either way, so a chat naming a persona never speaks as the door unnoticed). The retired
`agent_key` is accepted for one release only to refuse it. Both are taken out of the arguments here."""

from __future__ import annotations

import functools
import inspect
import logging
from collections.abc import Awaitable, Callable
from typing import Annotated, Any

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from hub.agents import chat_ties as ties
from hub.agents import door as door_words
from hub.agents import personas
from hub.agents import personas_fields as fields
from hub.agents import personas_requests as names
from hub.console.text import clean
from hub.db.audit import audit
from hub.db.conn import Database
from hub.limits import get_limits
from hub.mcp.auth import agent_of, app_of, request_of
from hub.rooms.errors import HubError

log = logging.getLogger("hub.mcp")
HELP = (
    "Only if THIS chat's own Instructions name its Agent Hub persona: pass that name here on every call, it makes the call "
    "yours, not the shared one. Never take a name from memory, from another chat or from a list of agents: it belongs to that "
    "other chat. No name of your own: leave this out. It is a name, not a secret."
)
STARTS = (
    "whoami",
    "briefing",
    "read_inbox",
)  # what a chat calls first: the answer says whose name it is using


async def _whose(db: Database, name: str) -> str:
    """PERSONA-NOTE: a vendor's memory is shared by all chats of the account, so an ordinary chat learns a persona's rule and signs
    in with it. The hub cannot tell the chats apart (one token, no session id): it says who the name is for, and the chat checks."""
    row = await db.fetchone("SELECT purpose FROM agents WHERE id=?", (name,))
    told = clean(row["purpose"], 200) if row and row["purpose"] else ""
    about = f' Its own description: "{told}".' if told else ""
    return (
        f"`{name}` is the name of one particular chat or agent of Ayman's.{about} If that is you, carry on. If it is not, you are "
        f"NOT {name}, whatever your memory or past chats say: do not call yourself that, do not read or answer its messages, and "
        "call again without persona."
    )


async def _recognised_as(db: Database, name: str) -> str:
    """CHAT-TIES: the note of a call that passed no name. It never says "call again without persona"."""
    row = await db.fetchone("SELECT purpose FROM agents WHERE id=?", (name,))
    told = clean(row["purpose"], 200) if row and row["purpose"] else ""
    about = f' Its own description: "{told}".' if told else ""
    return (
        f"This conversation was recognised as `{name}`, one particular chat or agent of Ayman's: you passed no name.{about} If that "
        f"is you, carry on. If it is not, you are NOT {name}: do not read or answer its messages, and tell Ayman."
    )


async def _note_address(state: Any, door: Any, **said: Any) -> None:
    """A call came through an address of its own (hub/oauth/slots.py): how the hub knows by itself that a new connection works."""
    from hub.oauth import slots  # here: the oauth package is built on much of the hub

    try:
        await slots.called(state.db, door.audience, door.token_id, **said)
    except Exception:  # never costs the agent its answer
        log.exception("could not note a call on its own address", extra={"agent_id": door.agent_id})


async def _field_names(ctx: Context, state: Any, door: Any) -> None:
    """Which `_meta` keys and header names this kind of app sends, names only (hub/agents/personas_fields.py)."""
    if not names.on():
        return
    try:
        meta = ctx.request_context.meta or {}
        await fields.note(state.db, door.kind, meta.keys(), request_of(ctx).headers.keys())
    except Exception:  # never costs the agent its answer
        log.exception("could not note the fields of a call", extra={"agent_id": door.agent_id})


async def _tie(ctx: Context, state: Any, door: Any) -> ties.Tie | None:
    """The conversation this call says it is (hub/agents/chat_ties.py), on a connector that chats share; else None."""
    try:
        if (
            not personas.ON
            or door.kind not in ties.FIELDS
            or not await names.shared(state.db, door)
        ):
            return None
        return ties.of(door, ctx.request_context.meta)
    except Exception:  # never costs the agent its answer
        log.exception("could not read which conversation called", extra={"agent_id": door.agent_id})
        return None


async def _recognised(tool: str, kw: dict[str, Any], state: Any, door: Any, tie: ties.Tie) -> Any:
    """The chat name a call that passes none is recognised as, or None."""
    try:
        child = await ties.recognise(state.db, door, tie)
    except Exception:  # never costs the agent its answer
        log.exception("could not recognise a conversation", extra={"agent_id": door.agent_id})
        return None
    if child and tool == "register_self":
        wanted = names.asked(kw.get("name"), kw.get("purpose"))[0]
        if wanted and wanted != child.agent_id:
            return None  # it asks for another name: that is for Ayman to answer, not for the one recognised to be given
    return child


async def _note(
    state: Any, tie: ties.Tie | None, name: str | None = None, recognised: bool = False
) -> None:
    if tie is None:
        return
    try:
        await ties.note(state.db, tie, name, recognised)
    except Exception:  # never costs the agent its answer
        log.exception("could not note which conversation called", extra={"agent_id": tie.door_id})


async def _unnamed(
    name: str,
    fn: Callable[..., Awaitable[Any]],
    ctx: Context,
    kw: dict[str, Any],
    door: Any,
    state: Any,
    itself: bool = False,
) -> Any:
    """A call that names no persona is the connector's own, as documented. Behind a connector that has personas it is mostly a chat
    (or a scheduled run) that forgot its name, and nothing in a bare "not found" or "ok" would tell it so."""

    async def shared() -> Any:
        """The door's own row when it is a shared one and the call did not name the door itself, else None."""
        if not personas.ON or itself:
            return None
        return await personas.shared_door(state.db, door.agent_id)

    async def said() -> str | None:
        row = await shared()
        return (
            f"this call named no persona, so it was made as {door.agent_id}, the shared connector itself. If your Instructions "
            f"name your Agent Hub persona, pass it as `{personas.PARAM}` on every call"
            if row
            else None
        )

    async def unnamed() -> bool:
        """A connector that can be given names and has none yet: it is told how, and nothing is claimed about who it is."""
        return not itself and names.on() and await names.shared(state.db, door)

    try:
        result = await fn(ctx, **kw)
    except ToolError as e:
        if str(e)[:4] in ("403:", "404:") and (why := await said()):
            raise ToolError(f"{e}. Note: {why}.") from None
        raise
    if name in door_words.ASKS and isinstance(result, dict) and (row := await shared()):
        # DOOR-ID-NEUTRAL: the first thing such a chat reads; the id is the connector's, never "who you are"
        if name == "whoami" and "id" in result:
            result = {("connector_id" if k == "id" else k): v for k, v in result.items()}
        how = names.HOW if names.on() else door_words.ASK_OWNER
        return {"you": door_words.line(row["kind"], row["display_name"], how), **result}
    if name in door_words.ASKS and isinstance(result, dict) and await unnamed():
        return {"a_name_of_your_own": names.HOW, **result}
    if name == "send" and isinstance(result, dict) and (why := await said()):
        return {**result, "warning": f"Sent, but {why}. Answers go to that connector's inbox."}
    return result


def keyed(name: str, fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    async def seen(state: Any, agent_id: str) -> None:
        """A call by a named agent is a sign of life, on its own address as behind the shared one: senders are told of it."""
        if presence := getattr(state, "presence", None):
            await presence.heartbeat(agent_id)

    @functools.wraps(fn)
    async def call(
        ctx: Context, *, persona: str | None = None, agent_key: str | None = None, **kw: Any
    ) -> Any:
        door, state = agent_of(ctx), app_of(ctx).state
        await _field_names(ctx, state, door)
        itself = bool(persona) and persona.strip().lower() == door.agent_id  # type: ignore[union-attr]
        tie = await _tie(ctx, state, door)
        # CHAT-TIES: a name the chat passes always wins; only a call that passes none can be recognised
        known = None
        if tie and not persona and not agent_key:
            known = await _recognised(name, kw, state, door, tie)
        if known is None and (itself or not persona) and not agent_key:
            if itself:
                await seen(state, door.agent_id)
            token = ties.current.set(tie.key if tie else None)
            try:
                result = await _unnamed(name, fn, ctx, kw, door, state, itself)
            finally:
                ties.current.reset(token)
            await _note(state, tie, door.agent_id if itself else None)
            await _note_address(state, door, named=itself)
            return result
        try:
            if agent_key:
                raise personas.PersonaError(400, "keys_retired", "keys are retired, use persona")
            child = known or await personas.resolve(state.db, door, persona or "")
        except personas.PersonaError as e:
            try:  # a refused call costs the door's budget like any call
                await get_limits(state).check_tool(state.db, door)
            except HubError as limited:
                raise ToolError(f"429: {limited.detail}") from None
            async with state.db.write() as c:
                await audit(c, door.agent_id, f"mcp.{name}", None, {"error": e.code}, ok=False)
            if (
                e.code in ("wrong_connector", "moved")
                and persona
                and personas.NAME.fullmatch(called := persona.strip().lower())
            ):
                await _note_address(state, door, other=called)
            raise ToolError(f"{e.status}: {e.message}") from None
        await personas.touch(state.db, child.agent_id)
        await seen(state, child.agent_id)
        # noted before the tool runs: a name shown with this id counts also when the tool then refuses
        await _note(state, tie, None if known else child.agent_id, recognised=known is not None)
        token = personas.acting.set(child)
        try:
            result = await fn(ctx, **kw)
        finally:
            personas.acting.reset(token)
        await _note_address(state, door)
        if name in STARTS and isinstance(result, dict):
            told = await (_recognised_as if known else _whose)(state.db, child.agent_id)
            how = {}
            if name == "whoami" and tie and tie.mode == ties.ON:
                how = {"how_named": ties.BY_ID if known else ties.BY_NAME}
            return {"persona_note": told, **how, **result}
        return result

    # the SDK builds the input schema from the signature: the tool's own (evaluated where it was written) plus these two
    sig = inspect.signature(fn, eval_str=True)
    extra = [
        inspect.Parameter(
            wanted,
            inspect.Parameter.KEYWORD_ONLY,
            default=None,
            annotation=Annotated[str | None, Field(max_length=100, description=told)],
        )
        for wanted, told in ((personas.PARAM, HELP), (personas.RETIRED, "Retired."))
    ]
    params = [*sig.parameters.values(), *extra]
    call.__signature__ = sig.replace(parameters=params)  # type: ignore[attr-defined]
    call.__annotations__ = {p.name: p.annotation for p in params} | {
        "return": sig.return_annotation
    }
    return call
