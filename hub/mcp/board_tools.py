"""MCP tools of Brain + Board: facts about Ayman (hub/facts) and items an agent is asked to handle (hub/owners). Offered only when
the part's SETTING is not off at the start (`configure`, from create_app), so with the defaults no tool list changes. The hub_state
override then switches shadow and on without a restart; off, a tool answers 404.

`with_card` puts the Now card on an answer: always with whoami and briefing, which start a session, and otherwise once a day per
agent and again when the card changed (the endpoint is stateless, so the hub does not see where a session starts)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context
from pydantic import AwareDatetime, Field

from hub.auth.deps import AuthContext
from hub.facts import api as facts_api
from hub.facts import attach, service
from hub.facts.rules import Category
from hub.mcp.tools import hub_ctx, need, tool
from hub.mcp.voice import VOICE_KIND
from hub.owners.service import NOTE_MAX, OUTCOME_MAX, TARGET_MAX, Owners
from hub.rooms.errors import HubError

log = logging.getLogger("hub.mcp")

FACTS = ("remember", "read_facts")
ITEMS = ("my_items", "accept_item", "claim_act", "finish_item", "refuse_item", "report_item")
STARTS = ("whoami", "briefing")
_on = {"facts": False, "items": False}


def configure(*, facts: bool, items: bool) -> None:
    _on.update(facts=facts, items=items)


def offered(name: str, reduced: bool) -> bool:
    """Facts also for connectors (hub/facts/service.py treats what they say as a claim and shows them the card only); items only
    for agents on the hub's own machines."""
    if name in FACTS:
        return _on["facts"]
    return _on["items"] and not reduced


# ---- the Now card ------------------------------------------------------------------------------------
async def with_card(state: Any, who: AuthContext, name: str, result: Any) -> Any:
    """Only for one that may read: a token for sending alone learns nothing from an answer. None for a voice agent: its
    answers are cut to a few fields (hub/mcp/voice.py), so it would count as had and never be seen."""
    cfg = getattr(state, "facts", None)
    if not _on["facts"] or cfg is None or not isinstance(result, dict):
        return result
    if "hub:read" not in who.scopes or who.kind == VOICE_KIND:
        return result
    try:
        now = datetime.now(UTC)
        # a new session of the same agent on the same day needs it too, also two that start at once: no key, always sent
        key = None if name in STARTS else f"{who.agent_id}|{now:%Y-%m-%d}"
        text = await attach.for_session(
            state.db, key, await service.mode(state.db, cfg), now, cfg.tz
        )
    except Exception:  # the card never costs an agent its answer
        log.exception("the Now card could not be added")
        return result
    return {**result, "now_card": text} if text else result


# ---- facts ---------------------------------------------------------------------------------------------
async def _facts(ctx: Context, scope: str) -> tuple[Any, Any, service.Config, datetime]:
    who, state = hub_ctx(ctx)
    need(who, scope)
    cfg = getattr(state, "facts", None) or service.Config()
    if await service.mode(state.db, cfg) == "off":
        raise HubError(404, "facts are off")
    return who, state.db, cfg, datetime.now(UTC)


Categories = Literal[
    "priority", "venture", "job", "home", "role", "preference", "temporary", "permission", "routing", "money", "identity",
    "other",
]  # fmt: skip
Name = Annotated[str, Field(min_length=1, max_length=service.MAX_NAME)]


@tool(
    "Tell the hub something Ayman said that will matter later, one fact per call: subject 'Blue Kite', attribute 'status', value "
    "'paused'. `quote` is his exact words, `message_id` his hub message if there is one: the hub checks them, and asks him when it "
    "is not sure. Something that ends (a trip, a pause) needs `valid_to`. For what you read in a mail or on a page give "
    "origin='outside': that is a claim at most. Do not send guesses, passwords, card or ID numbers.",
    public=False,  # listed only while facts are not off, so never part of the public set
)
async def remember(
    ctx: Context,
    subject: Name,
    attribute: Annotated[str, Field(min_length=1, max_length=40)],
    value: Annotated[str, Field(min_length=1, max_length=service.MAX_VALUE)],
    quote: Annotated[str, Field(min_length=1, max_length=service.MAX_QUOTE)],
    category: Categories = "other",
    message_id: Annotated[str | None, Field(max_length=64)] = None,
    origin: Literal["his_words", "system", "signed", "note", "outside"] = "his_words",
    valid_from: AwareDatetime | None = None,
    valid_to: AwareDatetime | None = None,
) -> dict[str, Any]:
    who, db, cfg, now = await _facts(ctx, "hub:send")
    said = service.Remember(
        subject=subject, attribute=attribute, value=value, category=Category(category), quote=quote, message_id=message_id,
        origin=origin, valid_from=valid_from, valid_to=valid_to,
    )  # fmt: skip
    return await facts_api.remembered(db, who, said, now, cfg)


@tool(
    "What is true about Ayman now, each fact with its source and date. With `subject` only that one, with history=true also what was "
    "true before.",
    # not read_only: before it reads, it may write what time has changed (hub/facts/service.py `settle`)
    public=False,
)
async def read_facts(
    ctx: Context, subject: Name | None = None, history: bool = False
) -> dict[str, Any]:
    who, db, cfg, _ = await _facts(ctx, "hub:read")
    if subject is None:
        return await facts_api.listed(db, who, cfg)
    return await facts_api.about(db, who, subject, history, cfg)


# ---- items -----------------------------------------------------------------------------------------------
async def _owners(ctx: Context, scope: str = "hub:send") -> tuple[Any, Owners, datetime]:
    who, state = hub_ctx(ctx)
    owners: Owners | None = getattr(state, "owners", None)
    if owners is None or await owners.mode() == "off":
        raise HubError(404, "items are off")
    need(who, scope)
    return who, owners, datetime.now(UTC)


Item = Annotated[str, Field(max_length=64, description="the item's id, as the hub gave it to you")]
Turn = Annotated[int, Field(ge=1, description="the turn, as the hub gave it to you")]
Token = Annotated[str, Field(max_length=200, description="from accept_item")]


@tool("The items that are mine right now, with the turn and by when.", read_only=True, public=False)
async def my_items(ctx: Context) -> dict[str, Any]:
    who, owners, _ = await _owners(ctx, "hub:read")
    return {"items": await owners.mine(who)}


@tool(
    'Take an item the hub offered you, within 5 minutes of the offer. Returns the token for claim_act and finish_item. "This '
    'turn is not yours or is over" means: stop, there is nothing to do.',
    public=False,
)
async def accept_item(ctx: Context, item_id: Item, turn: Turn) -> dict[str, Any]:
    who, owners, now = await _owners(ctx)
    return await owners.accept(who, item_id, turn, now)


@tool(
    "Ask BEFORE anything of an item leaves the hub or changes the calendar: act is send_mail (target: one address), send_message or "
    "change_calendar; for money, permissions, accounts and the like use their own act and Ayman is asked. Act only when "
    '`granted` is true, once; "claimed by" means it was done or tried already: do not repeat it.',
    public=False,
)
async def claim_act(
    ctx: Context,
    item_id: Item,
    turn: Turn,
    token: Token,
    act: Annotated[str, Field(max_length=40)],
    target: Annotated[
        str, Field(max_length=TARGET_MAX, description="who or what the act is for")
    ],
) -> dict[str, Any]:  # fmt: skip
    who, owners, now = await _owners(ctx)
    return await owners.claim_action(who, item_id, turn, token, act, target, now)


@tool(
    "Close an item you accepted, with what came of it in one line of your own words. needs_him=true when Ayman has to do something: "
    "then he is told.",
    public=False,
)
async def finish_item(
    ctx: Context,
    item_id: Item,
    turn: Turn,
    token: Token,
    outcome: Annotated[str, Field(max_length=4 * OUTCOME_MAX)],
    needs_him: bool = False,
) -> dict[str, Any]:
    who, owners, now = await _owners(ctx)
    return await owners.finish(who, item_id, turn, token, outcome, now, needs_him=needs_him)


@tool("Give an item back at once: the next agent is asked, or Ayman.", public=False)
async def refuse_item(
    ctx: Context, item_id: Item, turn: Turn, token: Token | None = None
) -> dict[str, Any]:
    who, owners, now = await _owners(ctx)
    await owners.refuse(who, item_id, turn, now, token)
    return {"item_id": item_id, "refused": True}


@tool(
    "Tell the hub of a mail, recording or event you came across that somebody should handle, INSTEAD of messaging Ayman about it. "
    "`ids` are [source, id] pairs, source being gmail, message_id, ical, calendar_event, meeting or flight; the hub finds out "
    "whether it is known already. `note`: one line of your own.",
    public=False,
)
async def report_item(
    ctx: Context,
    ids: Annotated[list[Annotated[list[str], Field(min_length=2, max_length=2)]], Field(max_length=5)],
    kind: Literal["mail", "recording", "forwarded", "report"] = "report",
    note: Annotated[str, Field(max_length=4 * NOTE_MAX)] = "",
) -> dict[str, Any]:  # fmt: skip
    who, owners, now = await _owners(ctx)
    return await owners.report(who, [(s, i) for s, i in ids], kind, note, now)
