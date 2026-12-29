"""Which tools an app was last told it has, and what to say when the hub has more since.

The hub offers its tools when an app asks (tools/list); when that is, the app decides, and some ask once in their life. So the hub notes
per connector when it last answered and with what: hub_state `tools_list:<agent>` = {hash, names}, updated_at = when. A persona has its
connector's list, for the app knows the connector only. Three readers of that note: the agent itself is told once (`news`, with whoami
or briefing), Ayman sees it on the agent's card (`line`, `flag`), and nothing is pushed.

What the note cannot show: a connector used by several clients of one vendor (a cloud session that asks each time, a chat that keeps
its list) has one note, the newest; and in ChatGPT a new tool can stay off after a refresh. So no text relies on it: each names a way
that works with the first tools too (hub/mcp/core_tools.py)."""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Iterable
from datetime import datetime
from typing import Any, NamedTuple

from hub.auth.deps import AuthContext
from hub.auth.tokens import in_seconds
from hub.db.conn import Database
from hub.db.util import now
from hub.mcp.core_tools import CORE

log = logging.getLogger("hub.mcp")
LIST, TOLD = "tools_list:", "tools_told:"
SAME_S = 600  # an app that asks at every session: the same answer is noted once in this time
CLOUD = ("public", "external")
# How each app fetches the list again (vendor pages: docs/40-agent-integrations.md, checked 2026-12-29)
REFRESH = {
    "chatgpt": "in ChatGPT on the web, open Plugins (chatgpt.com/plugins), then the hub's connector, press Refresh, switch on the new "
    "tools and start a new chat",
    "claude_app": "Claude does it by itself, mostly within a day; at once: claude.ai, Customize > Connectors, the hub's connector, "
    "Disconnect, then Connect, and a new chat",
    "gemini": "in Gemini, Settings > Connected Apps, More details at the hub's app, Disconnect, then link it again, and a new chat",
    "perplexity": "in Perplexity, Plugins > Installed (or Customize > Connectors), Disconnect the hub, then Connect",
}
LOCAL = "reconnect the hub with /mcp, or start a new session"
BY_HAND = ("chatgpt", "gemini", "perplexity")  # nothing says that these ask again by themselves


class Offer(NamedTuple):
    names: tuple[str, ...]
    hash: str  # of the whole definitions: a changed description or argument counts


class Note(NamedTuple):
    at: str
    names: frozenset[str]
    hash: str


def offer(tools: Iterable[Any]) -> Offer:
    listed = [t.model_dump(mode="json", by_alias=True, exclude_none=True) for t in tools]
    said = json.dumps(listed, sort_keys=True, ensure_ascii=False)
    return Offer(
        tuple(sorted(t["name"] for t in listed)), hashlib.sha256(said.encode()).hexdigest()[:16]
    )


async def noted(db: Database, connector: str) -> Note | None:
    row = await db.fetchone(
        "SELECT value, updated_at FROM hub_state WHERE key=?", (LIST + connector,)
    )
    if row is None:
        return None
    had = json.loads(row["value"])
    return Note(row["updated_at"], frozenset(had["names"]), had["hash"])


async def _put(c: Any, key: str, value: str, only_new: bool = False) -> bool:
    """`only_new`: a value that is there already is left alone. False = nothing was written."""
    cur = await c.execute(
        "INSERT INTO hub_state(key, value, updated_at, updated_by) VALUES (?,?,?,'tool-lists')"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at"
        " WHERE NOT ? OR hub_state.value != excluded.value",
        (key, value, now(), int(only_new)),
    )
    return cur.rowcount == 1


async def answered(state: Any, who: AuthContext, given: Offer) -> None:
    """tools/list was answered. Never fails that answer."""
    try:
        had = await noted(state.db, who.agent_id)
        if had and had.hash == given.hash and had.at > in_seconds(-SAME_S):
            return
        async with state.db.write() as c:
            if had is None:  # one row per agent: those of ended sessions go when a new one comes
                for key in (LIST, TOLD):
                    await c.execute(
                        "DELETE FROM hub_state WHERE substr(key, 1, ?)=? AND substr(key, ?) NOT IN (SELECT id FROM agents WHERE"
                        " revoked_at IS NULL AND (expires_at IS NULL OR expires_at > ?))",
                        (len(key), key, len(key) + 1, now()),
                    )
            await _put(c, LIST + who.agent_id, json.dumps({"hash": given.hash, "names": given.names}))  # fmt: skip
    except Exception:
        log.exception("could not note the tool list", extra={"agent_id": who.agent_id})


def _missing(had: Note | None, given: Offer, tier: str) -> list[str]:
    """The tools the app may lack. Never seen to ask: a cloud app may hold the very first list; a local one asks at every start."""
    if had is None and tier not in CLOUD:
        return []
    return sorted(set(given.names) - (CORE if had is None else had.names))


async def news(state: Any, who: AuthContext) -> dict[str, str]:
    """For whoami and briefing: {tools_news}, once per agent (each persona is a chat of its own) and set of tools."""
    hub = getattr(state, "mcp", None)
    if hub is None:
        return {}
    try:
        had = await noted(state.db, who.door_id or who.agent_id)
        if not (new := _missing(had, await hub.offer(who.kind, who.tier), who.tier)):
            return {}
        mark = json.dumps([had is not None, new])
        told = await state.db.fetchone(
            "SELECT value FROM hub_state WHERE key=?", (TOLD + who.agent_id,)
        )
        if told and told["value"] == mark:
            return {}
        async with state.db.write() as c:
            if not await _put(c, TOLD + who.agent_id, mark, only_new=True):
                return {}  # said by another call of this agent, a moment ago
    except Exception:  # never costs an agent its answer
        log.exception("could not say which tools are new", extra={"agent_id": who.agent_id})
        return {}
    start = (
        f"Added since your app last fetched its list of hub tools ({had.at[:10]})"
        if had
        else "Your app has not fetched its list of hub tools since the hub notes that, so it may lack"
    )
    return {
        "tools_news": f"{start}: {', '.join(new)}. If you do not have them, the list is refreshed by the person who owns the app: "
        f'{REFRESH.get(who.kind, LOCAL)}. You can read everything without them: get_history(room, query="id:ID") gives a whole '
        'message, get_history(room, query="file:ID") the text of a file. (Said once.)'
    }


# ---- for Ayman ---------------------------------------------------------------------------------------
def _day(ts: str) -> str:
    at = datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone()
    return f"{at.day} {at:%b %H:%M}"


async def card(state: Any, agent_id: str, kind: str, tier: str) -> dict[str, str] | None:
    """What his page says of an agent's tool list: {line, how, flag}. `flag` only when the app will not catch up by itself."""
    hub = getattr(state, "mcp", None)
    if hub is None or kind in ("human", "system"):
        return None
    door = await state.db.fetchone(
        "SELECT door_id FROM personas WHERE agent_id=? AND revoked_at IS NULL", (agent_id,)
    )
    had = await noted(state.db, door["door_id"] if door else agent_id)
    given: Offer = await hub.offer(kind, tier)
    if had is None and tier not in CLOUD:
        return None  # a program that uses the REST API, or a session from before the hub noted this
    from hub.oauth.families import vendor  # here: the oauth package is built on much of the hub

    new = _missing(had, given, tier)
    where = f"refresh the connector in {vendor(kind)[0]}" if tier in CLOUD else LOCAL
    if had is None:
        line = "tool list not fetched since the hub notes it"
        by_hand = kind == "chatgpt"  # known to keep its first list; of the others nobody knows
    else:
        line = f"tool list from {_day(had.at)}, {len(given.names) - len(new)} of {len(given.names)} tools"
        by_hand = kind in BY_HAND
        if not new and had.hash != given.hash:
            line += ", some described anew since"
    if new and (had or by_hand):
        line += f": {where}"
    return {
        "line": line,
        "how": REFRESH.get(kind, LOCAL) if new else "",
        "flag": line if new and by_hand else "",
    }


async def flag(state: Any, cards: dict[str, Any]) -> dict[str, Any]:
    """The Agents page: a cloud app that lacks tools until Ayman refreshes it carries that on its card, last of its flags."""
    for device in cards["devices"]:
        for a in device["agents"]:
            if a["tier"] in CLOUD and (got := await card(state, a["id"], a["kind"], a["tier"])):
                if got["flag"]:
                    a["flags"].append({"label": "old tool list", "level": "warn", "tip": f"{got['flag']} ({got['how']})"})  # fmt: skip
    return cards
