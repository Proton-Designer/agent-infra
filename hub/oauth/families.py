"""One sign-in = one FAMILY: the refresh tokens descended from one approved request, and the access token issued with each.

The family is the unit everything that ends a sign-in works on. An agent can hold several (hub and Brain address, a second
device, a reconnect), and ending one never touches another. A family is open while it holds a LIVE refresh token: not used, not
revoked, not expired. Every ending goes through `end`, and `connection_ended` is the only place that tells Ayman about one."""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from urllib.parse import urlsplit

from hub import alive, clockguard
from hub.agents import label
from hub.auth.audit import audit
from hub.auth.tokens import in_seconds
from hub.console import timefmt
from hub.db.conn import Database
from hub.db.util import now
from hub.messages import attention, system_posts

log = logging.getLogger("hub.oauth")

IDLE_DAYS = 30  # a refresh token nobody uses for this long is over
WARN_DAYS = 5  # Ayman hears of it this long before
SWEEP_S = 3600.0
# found only this long after it ran out (the hub did not look before, or was off): no alarm any more
LATE_S = 2 * 86400
LIVE = "used_at IS NULL AND revoked_at IS NULL AND expires_at > ?"
Posts = list[tuple[str, int | None]]  # (room, message seq) to publish after the commit

# agent kind -> (vendor name, where Ayman reconnects it): the words of the alerts and of the Agents page
VENDORS = {
    "claude_app": ("Claude", "claude.ai > Settings > Connectors"),
    "chatgpt": ("ChatGPT", "ChatGPT > Settings > Apps & Connectors"),
    "gemini": ("Gemini", "Gemini > Connected apps"),
    "perplexity": ("Perplexity", "Perplexity > Settings > Connectors"),
}
REASONS = {
    "replay": "an old sign-in token was used again",
    "code_replay": "a sign-in code was used twice",
    "expired": f"it was not used for {IDLE_DAYS} days, so its sign-in ran out",
    "disconnected": "the app signed out",
    "superseded": "its old address was closed with Finish move, and it has no sign-in on the new one",
    "closed": "you closed the address of its own again",
    "revoked": "you revoked it",
}
REPLAYS = ("replay", "code_replay")


def vendor(kind: str) -> tuple[str, str]:
    return VENDORS.get(kind, ("its app", "that app's connector settings"))


async def is_open(c: Any, family: str) -> bool:
    async with c.execute(
        f"SELECT 1 FROM oauth_refresh WHERE family=? AND {LIVE}", (family, now())
    ) as cur:
        return await cur.fetchone() is not None


async def _works(c: Any, agent_id: str) -> bool:
    """Has this agent a sign-in left? One that is still a persona also speaks through its connector's (it is being moved to an
    address of its own, and the old way works until the owner retires it)."""
    async with c.execute(
        "SELECT 1 FROM oauth_refresh WHERE (agent_id=? OR agent_id IN"
        f" (SELECT door_id FROM personas WHERE agent_id=? AND revoked_at IS NULL)) AND {LIVE}",
        (agent_id, agent_id, now()),
    ) as cur:
        return await cur.fetchone() is not None


async def _agent(c: Any, agent_id: str) -> tuple[str, str, str, str] | None:
    """(label, app, where to reconnect, the personas that speak through it) of an agent that is not revoked. One of them with a
    sign-in at its own address is not cut off with it."""
    async with c.execute(
        "SELECT display_name, kind FROM agents WHERE id=? AND revoked_at IS NULL", (agent_id,)
    ) as cur:
        agent = await cur.fetchone()
    if agent is None:
        return None
    async with c.execute(
        "SELECT agent_id FROM personas WHERE door_id=? AND revoked_at IS NULL AND agent_id NOT IN"
        f" (SELECT agent_id FROM oauth_refresh WHERE {LIVE}) ORDER BY agent_id",
        (agent_id, now()),
    ) as cur:
        personas = ", ".join(r["agent_id"] for r in await cur.fetchall())
    return (label.owner_label(agent_id, agent["display_name"]), *vendor(agent["kind"]), personas)


async def _close(c: Any, family: str, reason: str, actor: str | None, **detail: Any) -> str | None:
    """The refresh tokens of one family and the access tokens issued with them, nothing else. Returns whose it was, or None when
    it was closed already."""
    ts = now()
    async with c.execute(
        "SELECT agent_id FROM oauth_refresh WHERE family=? AND revoked_at IS NULL LIMIT 1",
        (family,),
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        return None
    await c.execute(
        "UPDATE oauth_refresh SET revoked_at=? WHERE family=? AND revoked_at IS NULL", (ts, family)
    )
    await c.execute(
        "UPDATE tokens SET revoked_at=? WHERE revoked_at IS NULL"
        " AND id IN (SELECT token_id FROM oauth_refresh WHERE family=?)",
        (ts, family),
    )
    action = "oauth.replay" if reason in REPLAYS else "oauth.ended"
    await audit(c, actor, action, row["agent_id"], {"family": family, "reason": reason, **detail})
    return row["agent_id"]


async def _unclosed(c: Any, agent_id: str, extra: str = "") -> list[str]:
    async with c.execute(
        "SELECT DISTINCT family FROM oauth_refresh WHERE agent_id=? AND revoked_at IS NULL" + extra,
        (agent_id,),
    ) as cur:
        return [r["family"] for r in await cur.fetchall()]


async def connection_ended(c: Any, agent_id: str, family: str, reason: str) -> Posts:
    """A family of this agent just ended, for whatever reason. Ayman is alarmed only when it was the agent's last one: with another
    sign-in left the agent still works. A replay may mean a copied token, so then he gets a line all the same, without a push. A
    revoked agent has nothing to reconnect; whoever revoked it knows, or was told then."""
    works = await _works(c, agent_id)
    if works and reason not in REPLAYS:
        return []
    if (agent := await _agent(c, agent_id)) is None:
        return []
    if works:
        seq = await system_posts.dispatch_owner(
            c,
            f"{agent[0]}, {agent[1]}: one of its sign-ins was closed, because {REASONS[reason]}. It still works through another one. "
            "Usually the app only repeated itself. If it happens again, somebody else may have a copy: revoke the connector on the "
            "Security page, under Connections, and connect it again.",
            {"alert": f"oauth-replay:{family}"},
            cls=attention.REPORT,
        )
        return [(system_posts.OWNER_ROOM, seq)]
    for other in await _unclosed(c, agent_id):  # ran out too, not yet swept: one message, not two
        await _close(c, other, "expired", None)
    who, app, where, personas = agent
    seq = await system_posts.dispatch_owner(
        c,
        f"{who}, {app}, was disconnected from the hub: {REASONS[reason]}. "
        + (f"Cut off with it: {personas}. " if personas else "")
        + f"Reconnect the Agent Hub connector in {where}.",
        {"alert": f"oauth-disconnected:{family}"},
        cls=attention.INTERRUPT,
    )
    shared = await system_posts.insert_shared(c, "connector_disconnected")
    return [(system_posts.OWNER_ROOM, seq), (system_posts.OPS_ROOM, shared)]


async def end(
    c: Any, family: str, reason: str, *, actor: str | None = None, **detail: Any
) -> Posts:
    """End one family inside the caller's transaction. One that is already closed is left alone: no row, no alert."""
    agent_id = await _close(c, family, reason, actor, **detail)
    return [] if agent_id is None else await connection_ended(c, agent_id, family, reason)


async def end_all(
    c: Any, agent_id: str, reason: str, *, actor: str | None = None, slot: str | None = None
) -> Posts:
    """End every family of an agent (`slot`: only those on that address of its own; "" = on the shared /mcp and /brain/mcp)."""
    posts: Posts = []
    where = (
        "" if slot is None else f" AND resource LIKE '%/a/{slot}/%'" if slot else " AND resource NOT LIKE '%/a/%'"
    )  # fmt: skip
    for family in await _unclosed(c, agent_id, where):
        posts += await end(c, family, reason, actor=actor)
    return posts


async def publish(notifier: Any, posts: Posts) -> None:
    for room, seq in posts:
        await system_posts.published(notifier, room, seq)


async def _warn(c: Any, agent_id: str, until: str) -> Posts:
    """Once per sign-in: its audit row is the record that he was told."""
    async with c.execute(
        "SELECT 1 FROM audit_log WHERE at >= ? AND action='oauth.expiring' AND target=?"
        " AND json_extract(detail,'$.until')=?",
        (in_seconds(-(WARN_DAYS + 1) * 86400), agent_id, until),
    ) as cur:
        if await cur.fetchone() is not None:
            return []
    if (agent := await _agent(c, agent_id)) is None:
        return []
    who, app, _, personas = agent
    seq = await system_posts.dispatch_owner(
        c,
        f"{who}, {app}, has not used its sign-in lately: it runs out on {timefmt.on12(until)}. "
        + (f"These speak through it: {personas}. " if personas else "")
        + "To keep it, have it make any Agent Hub call before then.",
        {"alert": f"oauth-expiring:{agent_id}"},
        cls=attention.REPORT,
    )
    await audit(c, None, "oauth.expiring", agent_id, {"until": until})
    return [(system_posts.OWNER_ROOM, seq)]


async def _ran_out_long_ago(c: Any, families: list[str]) -> Posts:
    """The first check on a database with old sign-ins, or after the hub was off for days: one line for all, and no push."""
    owners = sorted({a for f in families if (a := await _close(c, f, "expired", None))})
    names = []
    for agent_id in owners:
        if (
            await _unclosed(c, agent_id)
            or await _works(c, agent_id)
            or (agent := await _agent(c, agent_id)) is None
        ):
            continue  # it works, or it ran out just now and is told by itself
        who, app, _, personas = agent
        names.append(f"{who}, {app}" + (f", with {personas}" if personas else ""))
    if not names:
        return []
    seq = await system_posts.dispatch_owner(
        c,
        f"No sign-in left, because they were not used for {IDLE_DAYS} days: {'; '.join(names)}. "
        "Reconnect the Agent Hub connector in the apps you still want to use.",
        {"alert": f"oauth-ran-out:{now()[:10]}"},
        cls=attention.REPORT,
    )
    return [(system_posts.OWNER_ROOM, seq)]


async def sweep(db: Database, notifier: Any = None) -> None:
    """End what ran out (nobody presents a token of an idle connector, so nothing else would notice), and warn of what will."""
    posts: Posts = []
    async with db.write() as c:
        async with c.execute(
            "SELECT family, MAX(expires_at) AS until FROM oauth_refresh WHERE revoked_at IS NULL AND used_at IS NULL"
            " GROUP BY family HAVING MAX(expires_at) <= ?",
            (now(),),
        ) as cur:
            over = [(r["family"], r["until"] <= in_seconds(-LATE_S)) for r in await cur.fetchall()]
        posts += await _ran_out_long_ago(c, [f for f, late in over if late])
        for family in [f for f, late in over if not late]:
            posts += await end(c, family, "expired")
        async with c.execute(
            f"SELECT agent_id, MAX(expires_at) AS until FROM oauth_refresh WHERE {LIVE}"
            " GROUP BY agent_id HAVING MAX(expires_at) <= ?",
            (now(), in_seconds(WARN_DAYS * 86400)),
        ) as cur:
            soon = [(r["agent_id"], r["until"]) for r in await cur.fetchall()]
        for agent_id, until in soon:
            posts += await _warn(c, agent_id, until)
    await publish(notifier, posts)


async def loop(db: Database, notifier: Any) -> None:
    while True:
        try:
            if not await clockguard.holds():
                await sweep(db, notifier)
            alive.beat()
        except Exception:
            log.exception("sign-in expiry sweep failed; trying again in an hour")
        await asyncio.sleep(SWEEP_S)


# ---------------------------------------------------------------- what the Connections panel shows
async def open_sign_ins(db: Database) -> list[dict[str, Any]]:
    """The open families, newest first: whose, on which address, since when, and when each was last refreshed."""
    rows = await db.fetchall(
        "SELECT family, agent_id, client_id, resource, MIN(created_at) AS since, MAX(used_at) AS refreshed FROM oauth_refresh"
        f" WHERE family IN (SELECT family FROM oauth_refresh WHERE {LIVE}) GROUP BY family ORDER BY since DESC",
        (now(),),
    )
    return [dict(r) for r in rows]


async def sign_ins_of(db: Database, agent_id: str) -> list[dict[str, Any]]:
    """The live sign-ins of one agent, for the owner to read before a grant that reaches all of them: app, address, since when,
    last used. No token and no id of one."""
    out = []
    for s in await open_sign_ins(db):
        if s["agent_id"] != agent_id:
            continue
        app = await db.fetchone(
            "SELECT client_name, client_id FROM oauth_requests WHERE id=?", (s["family"],)
        )
        used = await db.fetchone(
            "SELECT MAX(t.last_used_at) AS at FROM oauth_refresh r JOIN tokens t ON t.id=r.token_id WHERE r.family=?",
            (s["family"],),
        )
        out.append(
            {
                "app": (app["client_name"] if app else "") or "no name",
                "from": urlsplit((app["client_id"] if app else None) or s["client_id"]).hostname
                or "?",
                "address": urlsplit(s["resource"]).path,
                "signed_in": s["since"],
                "last_used": (used["at"] if used else None) or s["refreshed"],
            }
        )
    return out


async def last_calls(db: Database) -> dict[str, str]:
    """agent -> the last hub tool call through its OWN sign-ins: a connector's personas count for it, because they speak through it
    (`via` in their audit rows), and a persona that has an address already counts for itself there. From the audit log, because a
    token's own "last used" also counts a refresh or a tool listing, which an app does without ever calling. An empty inbox check
    leaves no row there. One range read (the log has no index by agent): for a page that is really drawn, not for the 5 s poll."""
    rows = await db.fetchall(
        "SELECT COALESCE(json_extract(detail, '$.via'), agent_id) AS agent, MAX(at) AS at FROM audit_log"
        " WHERE at >= ? AND action GLOB 'mcp.*' GROUP BY 1",
        (in_seconds(-IDLE_DAYS * 86400),),
    )
    return {r["agent"]: r["at"] for r in rows}
