"""Authorization-server logic: requests, owner approval, codes, access/refresh tokens, revocation.

Flow (docs: runbooks/phase4-public-endpoint.md): the client's browser lands on /oauth/authorize; the
hub validates the client (CIMD) and parks a PENDING request; the OWNER approves it from the private
dashboard (picking scopes), which maps the connector to a public-tier agent; the waiting browser page
then receives the authorization code and is redirected to the client. Everything secret is stored as
a SHA-256 hash. Access tokens are `tokens` rows bound to the public resource (RFC 8707 audience)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from hub.agents import brain_defaults, label, owner_view_lost
from hub.agents import service as agents
from hub.auth import scopes as sc
from hub.auth.audit import audit
from hub.auth.tokens import hash_token, in_seconds, issue_token
from hub.db.conn import Database
from hub.db.util import new_id, now
from hub.messages import attention, system_posts
from hub.oauth import families, slots

ACCESS_TTL_S = 3600
REFRESH_TTL_S = families.IDLE_DAYS * 24 * 3600
REQUEST_TTL_S = 600
CODE_TTL_S = 60
MAX_PENDING = 50  # global backstop
MAX_PENDING_PER_CLIENT = 3  # the oldest pending request of the same client is evicted
MAX_PENDING_PER_IP = 5
CLIENT_CACHE_S = 3600
DCR_TTL_S = (
    365 * 24 * 3600
)  # a registered client stays valid this long after its last sign-in or refresh (unused ones are pruned sooner)
DCR_UNUSED_S = (
    24 * 3600
)  # a registration that never got a grant is dropped after a day once the cap is hit
MAX_REGISTERED = 300  # global cap of registered clients
MAX_REGISTERED_PER_IP = 20
DCR_PREFIX = "dcr-"
AUTH_METHODS = ("none", "client_secret_post", "client_secret_basic")
CLIENT_KINDS = ("claude_app", "chatgpt", "gemini", "perplexity", "spectre", "voice")
# TASK-095: what an allow-listed app is granted, and the connector kind per client host (suffix match on the host name)
AUTO_SCOPES = ("hub:read", "hub:send", "hub:tasks", "brain:read")
AUTO_KINDS = (
    ("claude.ai", "claude_app"),
    ("anthropic.com", "claude_app"),
    ("chatgpt.com", "chatgpt"),
    ("openai.com", "chatgpt"),
    ("gemini.google.com", "gemini"),
    ("perplexity.ai", "perplexity"),
)
# where an app takes its code, when that is not a host of its own name: this exact host only, and only to pre-pick the form's kind
CODE_HOSTS = {"oauth-redirect.googleusercontent.com": "gemini"}


CLAUDE_CLIENT_ID = "https://claude.ai/oauth/mcp-oauth-client-metadata"


_slot_of = slots.slug_of


def auto_kind(client_id: str, allow: list[str] | tuple[str, ...]) -> str | None:
    """The connector kind when `client_id` is on the allow-list (exact URL, https) and its host maps to a known app; else None."""
    return _app_kind(client_id) if client_id in allow else None


def _app_kind(url: str) -> str | None:
    """The app whose host this https URL has, when it is one the hub knows."""
    u = urlsplit(url)
    host = (u.hostname or "").lower()
    if u.scheme != "https" or not host:
        return None
    for suffix, kind in AUTO_KINDS:
        if host == suffix or host.endswith("." + suffix):
            return kind
    return None


def _redirect_kind(url: str) -> str:
    """The app a code sent to this address goes to, when the hub knows it; else ""."""
    u = urlsplit(url)
    exact = CODE_HOSTS.get((u.hostname or "").lower()) if u.scheme == "https" else None
    return exact or _app_kind(url) or ""


VERIFIER = re.compile(r"^[A-Za-z0-9\-._~]{43,128}$")
CHALLENGE = re.compile(r"^[A-Za-z0-9_-]{43}$")
DOMAIN_SCOPE = re.compile(r"^brain:read:[a-z0-9][a-z0-9-]{0,60}(/[a-z0-9][a-z0-9-]{0,60})*$")
GRANTABLE = ("hub:read", "hub:send", "hub:tasks", "brain:read")


class OAuthError(Exception):
    def __init__(self, error: str, description: str = "") -> None:
        super().__init__(error)
        self.error, self.description = error, description


def _h(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def client_hash(meta: dict[str, Any]) -> str:
    """Identity of what the owner is asked to trust: the client's name and its redirect URIs."""
    return _h(
        json.dumps({"n": meta["client_name"], "r": list(meta["redirect_uris"])}, sort_keys=True)
    )


def normalize_resource(origin: str, value: str | None) -> str:
    """The audience a token will carry. Clients may name the origin or the MCP URL (spec examples
    allow both); only this hub's own resources are valid (RFC 8707 invalid_target otherwise)."""
    if value is None:
        return f"{origin}/mcp"
    v = value.rstrip("/")
    if v == origin:
        return f"{origin}/mcp"
    if v in (f"{origin}/mcp", f"{origin}/brain/mcp") or slots.slot_of(origin, v):
        return v  # TASK-139: /a/<slug>/mcp names a cloud-agent slot (its existence is checked by the caller)
    raise OAuthError("invalid_target", "unknown resource")


async def expire(db: Database) -> None:
    ts = now()
    async with db.write() as c:
        await c.execute(
            "UPDATE oauth_requests SET status='expired' WHERE status IN ('pending','approved','issued')"
            " AND expires_at <= ?",
            (ts,),
        )


# ---------------------------------------------------------------- client cache
async def cached_client(db: Database, client_id: str) -> dict[str, Any] | None:
    row = await db.fetchone(
        "SELECT name, redirect_uris, registered, auth_method FROM oauth_clients"
        " WHERE client_id=? AND expires_at > ?",
        (client_id, now()),
    )
    if row is None:
        return None
    return {
        "client_id": client_id,
        "client_name": row["name"],
        "redirect_uris": json.loads(row["redirect_uris"]),
        "registered": bool(row["registered"]),
        "auth_method": row["auth_method"],
    }


async def register_client(
    db: Database, *, name: str, redirect_uris: list[str], auth_method: str, ip: str
) -> dict[str, Any]:
    """RFC 7591: store a new client. Returns {client_id, client_secret?}: the secret (confidential
    methods only) is shown once; only its SHA-256 is kept. Capped globally and per address."""
    if auth_method not in AUTH_METHODS:
        raise OAuthError("invalid_client_metadata", "unsupported token_endpoint_auth_method")
    ts = now()
    async with db.write() as c:
        await c.execute(  # never while a sign-in of it lives: its secret is still needed to refresh
            "DELETE FROM oauth_clients WHERE registered=1 AND expires_at <= ? AND client_id NOT IN"
            f" (SELECT client_id FROM oauth_refresh WHERE {families.LIVE})",
            (ts, ts),
        )
        for col, val, cap in (("ip", ip, MAX_REGISTERED_PER_IP), (None, None, MAX_REGISTERED)):
            where = "registered=1" + (f" AND {col}=?" if col and val else "")
            args: tuple[Any, ...] = (val,) if col and val else ()
            async with c.execute(
                f"SELECT COUNT(*) AS n FROM oauth_clients WHERE {where}", args
            ) as cur:
                n = (await cur.fetchone())["n"]  # type: ignore[index]
            if n >= cap:  # first drop registrations that never connected (a day old), then refuse
                await c.execute(
                    f"DELETE FROM oauth_clients WHERE {where} AND fetched_at <= ? AND client_id NOT IN"
                    " (SELECT client_id FROM oauth_grants)",
                    (*args, in_seconds(-DCR_UNUSED_S)),
                )
                async with c.execute(
                    f"SELECT COUNT(*) AS n FROM oauth_clients WHERE {where}", args
                ) as cur:
                    n = (await cur.fetchone())["n"]  # type: ignore[index]
                if n >= cap:
                    raise OAuthError("temporarily_unavailable", "too many registered clients")
        client_id = DCR_PREFIX + secrets.token_urlsafe(18)
        secret = secrets.token_urlsafe(32) if auth_method != "none" else None
        await c.execute(
            "INSERT INTO oauth_clients(client_id,name,redirect_uris,fetched_at,expires_at,registered,"
            "auth_method,secret_hash,ip) VALUES (?,?,?,?,?,1,?,?,?)",
            (client_id, name, json.dumps(redirect_uris), ts, in_seconds(DCR_TTL_S), auth_method,
             _h(secret) if secret else None, ip),
        )  # fmt: skip
        await audit(
            c, None, "oauth.register", client_id, {"name": name[:100], "method": auth_method}
        )
    return {"client_id": client_id, **({"client_secret": secret} if secret else {})}


async def authenticate_client(db: Database, client_id: str, secret: str | None) -> None:
    """Token-endpoint client authentication. Only a REGISTERED client that was given a secret has
    to present it; public (`none`) and metadata-document clients are identified by PKCE alone. A registered client whose
    row is gone is refused: whether it had a secret can no longer be known."""
    row = await db.fetchone(
        "SELECT auth_method, secret_hash FROM oauth_clients WHERE client_id=? AND registered=1",
        (client_id,),
    )
    if row is None and client_id.startswith(DCR_PREFIX):
        raise OAuthError("invalid_client", "unknown client: register it again")
    if row is None or row["auth_method"] == "none":
        return
    if not secret or not hmac.compare_digest(row["secret_hash"] or "", _h(secret)):
        raise OAuthError("invalid_client", "client authentication failed")


async def store_client(db: Database, meta: dict[str, Any]) -> None:
    async with db.write() as c:
        await c.execute(
            "INSERT INTO oauth_clients(client_id,name,redirect_uris,fetched_at,expires_at) VALUES (?,?,?,?,?)"
            " ON CONFLICT(client_id) DO UPDATE SET name=excluded.name, redirect_uris=excluded.redirect_uris,"
            " fetched_at=excluded.fetched_at, expires_at=excluded.expires_at",
            (meta["client_id"], meta["client_name"], json.dumps(meta["redirect_uris"]), now(),
             in_seconds(CLIENT_CACHE_S)),
        )  # fmt: skip


# ---------------------------------------------------------------- authorization requests
async def create_request(
    db: Database,
    *,
    client: dict[str, Any],
    redirect_uri: str,
    state: str | None,
    scope: str,
    resource: str,
    code_challenge: str,
    ip: str = "",
) -> tuple[str, str]:
    """Park a pending request: (id, secret). The secret goes only to the waiting browser page.
    Pending requests are capped per client and per address (the OLDEST is evicted, so a flood cannot
    lock a legitimate connector out) and globally."""
    if redirect_uri not in client["redirect_uris"]:
        raise OAuthError("invalid_request", "redirect_uri is not registered for this client")
    if not CHALLENGE.fullmatch(code_challenge):
        raise OAuthError("invalid_request", "bad code_challenge")
    await expire(db)
    doc_hash = client_hash(client)
    grant = await db.fetchone(
        "SELECT g.doc_hash FROM oauth_grants g JOIN agents a ON a.id = g.agent_id"
        " WHERE g.client_id=? AND g.slot=? AND a.revoked_at IS NULL",
        (client["client_id"], _slot_of(resource)),
    )
    changed = int(grant is not None and grant["doc_hash"] != doc_hash)
    rid, secret = new_id(), secrets.token_urlsafe(32)
    async with db.write() as c:
        for col, val, cap in (("client_id", client["client_id"], MAX_PENDING_PER_CLIENT),
                              ("ip", ip, MAX_PENDING_PER_IP)):  # fmt: skip
            if col == "ip" and not val:
                continue
            await c.execute(
                f"UPDATE oauth_requests SET status='expired' WHERE id IN (SELECT id FROM oauth_requests"
                f" WHERE status='pending' AND {col}=? ORDER BY created_at, id"
                f" LIMIT MAX(0, (SELECT COUNT(*) FROM oauth_requests WHERE status='pending' AND {col}=?) - ?))",
                (val, val, cap - 1),
            )
        async with c.execute(
            "SELECT COUNT(*) AS n FROM oauth_requests WHERE status='pending'"
        ) as cur:
            total = (await cur.fetchone())["n"]  # type: ignore[index]
        if total >= MAX_PENDING:
            raise OAuthError("temporarily_unavailable", "too many pending authorizations")
        await c.execute(
            "INSERT INTO oauth_requests(id,secret_hash,client_id,client_name,redirect_uri,state,"
            "scope_requested,resource,code_challenge,ip,doc_hash,changed,status,created_at,expires_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?, 'pending', ?, ?)",
            (rid, _h(secret), client["client_id"], client["client_name"], redirect_uri, state,
             scope[:500], resource, code_challenge, ip, doc_hash, changed, now(), in_seconds(REQUEST_TTL_S)),
        )  # fmt: skip
        await audit(
            c,
            None,
            "oauth.authorize",
            rid,
            {"client_id": client["client_id"], "changed": bool(changed)},
        )
    return rid, secret


async def poll(db: Database, rid: str, secret: str) -> dict[str, Any]:
    """Status for the waiting page. When approved, hands out the code exactly once."""
    await expire(db)
    row = await db.fetchone("SELECT * FROM oauth_requests WHERE id=?", (rid,))
    if row is None or not hmac.compare_digest(row["secret_hash"], _h(secret)):
        return {"status": "unknown"}
    status = row["status"]
    if status == "approved":
        code = secrets.token_urlsafe(32)
        async with db.write() as c:
            cur = await c.execute(
                "UPDATE oauth_requests SET status='issued', code_hash=?, code_expires_at=?"
                " WHERE id=? AND status='approved'",
                (_h(code), in_seconds(CODE_TTL_S), rid),
            )
            won = cur.rowcount == 1
        if won:
            return {"status": "approved", "code": code, "row": dict(row)}
        status = "issued"
    return {"status": status, "row": dict(row)}


# ---------------------------------------------------------------- owner side
def checked_grant(scopes: list[str]) -> list[str]:
    ok = [s for s in scopes if s in GRANTABLE or DOMAIN_SCOPE.fullmatch(s)]
    if len(ok) != len(scopes) or not ok:
        raise OAuthError(
            "invalid_scope", "scopes must be hub:read/send/tasks, brain:read or brain:read:<domain>"
        )
    try:
        return sc.normalize(ok)
    except sc.ScopeError as e:
        raise OAuthError("invalid_scope", str(e)) from None


async def approve(
    db: Database,
    owner_id: str,
    rid: str,
    scopes: list[str],
    kind: str,
    confirm_changed: bool = False,
) -> str:
    """Owner approves a pending request: the connector becomes (or stays) a public-tier agent."""
    if kind and kind not in CLIENT_KINDS:
        raise OAuthError("invalid_request", "unknown connector kind")
    await expire(db)
    row = await db.fetchone("SELECT * FROM oauth_requests WHERE id=? AND status='pending'", (rid,))
    if row is None:
        raise OAuthError("invalid_request", "no such pending request")
    slot = await slots.get(db, _slot_of(row["resource"]))
    # an address that belongs to an agent already: approving says who may speak as it, not what it may do
    granted = None if slot and slot["agent_id"] else checked_grant(scopes)
    if row["changed"] and not confirm_changed:
        raise OAuthError(
            "confirm_required",
            "the client's name or redirect URIs CHANGED since you approved it: tick the confirmation",
        )
    # a connection that exists, or an address that is an agent's, has its kind; only a new one needs the owner to know it
    kind = kind or await _known_kind(db, row["client_id"], _slot_of(row["resource"]))
    if not kind:
        raise OAuthError(
            "invalid_request", "choose which app this is (Kind), then press Approve again"
        )
    return await _approve_row(db, owner_id, row, granted, kind, "oauth.approve")


async def _existing(db: Database, client_id: str, slot_slug: str) -> Any:
    """The agent this app is already, at this address: its kind and what it holds now; else None."""
    return await db.fetchone(
        "SELECT a.kind, a.scopes FROM oauth_grants g JOIN agents a ON a.id = g.agent_id"
        " WHERE g.client_id=? AND g.slot=? AND a.revoked_at IS NULL",
        (client_id, slot_slug),
    )


async def _known_kind(db: Database, client_id: str, slot_slug: str) -> str:
    """The kind of the agent this sign-in would be, when there is one already; else ""."""
    if there := await _existing(db, client_id, slot_slug):
        return there["kind"]
    slot = await slots.get(db, slot_slug)
    return slot["kind"] if slot and slot["agent_id"] else ""


async def auto_approve(db: Database, rid: str, kind: str) -> dict[str, Any]:
    """TASK-095: approve a pending request of an ALLOW-LISTED client without the owner. The caller has checked the allow-list
    (`auto_kind`). A client with an active grant keeps the scopes it has now (an owner who narrowed them is not overridden);
    a first connection gets AUTO_SCOPES. Audited as oauth.auto_approve (actor: none/system), including whether the client's
    metadata CHANGED since the last grant. Returns {agent_id, scopes, client_name, changed} for the #ops line."""
    if kind not in CLIENT_KINDS:
        raise OAuthError("invalid_request", "unknown connector kind")
    await expire(db)
    row = await db.fetchone("SELECT * FROM oauth_requests WHERE id=? AND status='pending'", (rid,))
    if row is None:
        raise OAuthError("invalid_request", "no such pending request")
    agent_id = await _approve_row(db, None, row, None, kind, "oauth.auto_approve")
    final = await db.fetchone("SELECT scopes FROM agents WHERE id=?", (agent_id,))
    return {
        "agent_id": agent_id,
        "scopes": json.loads(final["scopes"]) if final else [],
        "client_name": row["client_name"],
        "client_id": row["client_id"],
        "changed": bool(row["changed"]),
    }


async def _auto_scopes(db: Database, row: Any) -> list[str]:
    """What an allow-listed client gets: what it (or the agent of its slot) has now, else AUTO_SCOPES."""
    grant = await db.fetchone(
        "SELECT a.scopes FROM oauth_grants g JOIN agents a ON a.id = g.agent_id"
        " WHERE g.client_id=? AND g.slot=? AND a.revoked_at IS NULL",
        (row["client_id"], _slot_of(row["resource"])),
    )
    if (
        grant is None
        and (slot := await slots.get(db, _slot_of(row["resource"])))
        and slot["agent_id"]
    ):
        # TASK-139: a slot pre-bound to an existing agent (Duet) keeps that agent's current scopes
        grant = await db.fetchone(
            "SELECT scopes FROM agents WHERE id=? AND revoked_at IS NULL", (slot["agent_id"],)
        )
    existing = json.loads(grant["scopes"]) if grant else []
    existing = [
        s for s in existing if s != brain_defaults.CONTENT and s not in sc.BY_OWNER_ONLY
    ]  # CONTENT is added again on approval (the tier ceiling would refuse it here); the owner's own grant drops, and is said
    return checked_grant(existing or list(AUTO_SCOPES))


async def _approve_row(
    db: Database, actor: str | None, row: Any, granted: list[str] | None, kind: str, action: str
) -> str:
    """One transaction from "is it still waiting, has this app an agent already?" to the grant: an app that asks twice at the same
    moment (hub and Brain address), or a second press of Approve, never gets a second agent. `granted` None: `_auto_scopes`."""
    async with db.write() as c:
        if not await db.fetchone(
            "SELECT 1 FROM oauth_requests WHERE id=? AND status='pending'", (row["id"],)
        ):
            raise OAuthError("invalid_request", "no such pending request")
        return await _approve_in(c, db, actor, row, granted, kind, action)


async def _approve_in(
    c: Any,
    db: Database,
    actor: str | None,
    row: Any,
    wanted: list[str] | None,
    kind: str,
    action: str,
) -> str:
    auto = action == "oauth.auto_approve"
    slot_slug = _slot_of(row["resource"])
    slot = await slots.get(db, slot_slug) if slot_slug else None
    if (
        slot_slug and slot is None
    ):  # the owner removed nothing, but never mint an identity for an address that is not a slot
        raise OAuthError("invalid_target", "unknown resource")
    if auto and slots.needs_owner(slot, kind):
        raise OAuthError(
            "access_denied", "this sign-in on an agent's own address is Ayman's to approve"
        )
    async with c.execute(  # who holds the owner's grant now: this approval writes scopes afresh
        "SELECT id FROM agents WHERE instr(scopes, ?)", (f'"{sc.OWNER_VIEW}"',)
    ) as cur:
        had_view = {r["id"] for r in await cur.fetchall()}
    grant = await db.fetchone(
        "SELECT g.agent_id FROM oauth_grants g JOIN agents a ON a.id = g.agent_id"
        " WHERE g.client_id=? AND g.slot=? AND a.revoked_at IS NULL",
        (row["client_id"], slot_slug),
    )
    had: set[str] | None = None  # what the connection could do until now
    if grant:
        async with c.execute("SELECT scopes FROM agents WHERE id=?", (grant["agent_id"],)) as cur:
            had = set(json.loads((await cur.fetchone())["scopes"]))
    client = await cached_client(db, row["client_id"])
    uris = json.dumps(client["redirect_uris"] if client else [row["redirect_uri"]])
    # an agent that has an address keeps what it may do, whichever app signs in there (an app may register itself anew each time)
    keep = slot is not None and bool(slot["agent_id"])
    if slot is not None and keep:
        # but deen: a persona has its connector's scopes, and only at an address of its own do those for the Brain open anything
        granted = brain_defaults.without_deen(await slots.rights(db, slot["agent_id"]), slot["agent_id"])  # fmt: skip
    else:
        granted = wanted or await _auto_scopes(db, row)
    if (
        slot is not None and not grant
    ):  # TASK-139: the slot's identity is reused by every client that signs in on it
        agent_id = await _slot_agent(c, db, actor, row, granted, slot, uris)
    elif grant:
        agent_id = grant["agent_id"]
        await c.execute("UPDATE agents SET scopes=? WHERE id=?", (json.dumps(granted), agent_id))
        await c.execute(
            "UPDATE oauth_grants SET client_name=?, redirect_uris=?, doc_hash=? WHERE client_id=? AND slot=?",
            (row["client_name"], uris, row["doc_hash"], row["client_id"], slot_slug),
        )
    else:
        agent_id = await _create_agent(c, db, actor, row, granted, kind, uris)
    # TASK-121: the Brain defaults (content + the configured domains, personal/deen only for HUB_BRAIN_DEEN_AGENTS) on every approval
    if not keep:
        granted = brain_defaults.approve_scopes(granted, agent_id, auto=auto)
    # one rule for every path: what Ayman alone grants stays only through an approval he pressed himself, at the agent's own
    # address. The allow-list names the app, not the person who signs in with it.
    if auto or not keep:
        granted = [s for s in granted if s not in sc.BY_OWNER_ONLY]
    await c.execute("UPDATE agents SET scopes=? WHERE id=?", (json.dumps(granted), agent_id))
    if had is not None and not auto:
        await agents.follow_names(c, actor, agent_id, had, set(granted))
    if agent_id in had_view and sc.OWNER_VIEW not in granted:
        await owner_view_lost.noted(c, agent_id)
    await c.execute(
        "UPDATE oauth_requests SET status='approved', scopes_granted=?, agent_id=?, decided_at=? WHERE id=?",
        (json.dumps(granted), agent_id, now(), row["id"]),
    )
    detail: dict[str, Any] = {"agent_id": agent_id, "scopes": granted}
    if auto:
        detail |= {"client_id": row["client_id"], "kind": kind, "changed": bool(row["changed"])}
    await audit(c, actor, action, row["id"], detail)
    return agent_id


async def post_owner_line(db: Database, text: str, alert: str) -> int | None:
    """The auto-approval line, to Ayman only (it names a client and its scopes; the client chooses its own name)."""
    # an app just got access: worth interrupting him (TASK-244)
    return await system_posts.notify_owner(
        db, None, text, {"alert": alert}, cls=attention.INTERRUPT
    )


def ops_text(
    client_name: str, client_id: str, agent_id: str, scopes: list[str], changed: bool
) -> str:
    """'connected: <client> as <agent> ...': printable characters only, clipped (the name is self-declared by the client)."""
    name = (
        label.plain(client_name) or "no name"
    )  # never able to draw the "(host) as <id>" that follows
    host = (urlsplit(client_id).hostname or "?")[:60]
    domains = [s.rsplit(":", 1)[-1] for s in scopes if s.startswith("brain:read:")]
    shown = [s for s in scopes if not s.startswith("brain:read:")]
    if domains:  # keep the #ops line short: the domain list is in the audit entry and the console
        shown.append(
            f"brain domains ({len(domains)}{'' if 'personal/deen' not in domains else ', incl. deen'})"
        )
    return (
        f"connected: {name} ({host}) as {agent_id} \u00b7 scopes {', '.join(shown)} \u00b7 auto-approved (allow-listed app)"
        + (" \u00b7 its metadata CHANGED since the last grant" if changed else "")
        + ". Revoke it in the console Connections panel."
    )


async def _upsert_grant(c: Any, row: Any, agent_id: str, uris_json: str, slot: str) -> None:
    await c.execute(
        "INSERT INTO oauth_grants(client_id,slot,agent_id,client_name,redirect_uris,doc_hash,created_at)"
        " VALUES (?,?,?,?,?,?,?) ON CONFLICT(client_id,slot) DO UPDATE SET agent_id=excluded.agent_id,"
        " client_name=excluded.client_name, redirect_uris=excluded.redirect_uris,"
        " doc_hash=excluded.doc_hash, created_at=excluded.created_at",
        (row["client_id"], slot, agent_id, row["client_name"], uris_json, row["doc_hash"], now()),
    )


async def _new_agent(
    c: Any,
    db: Database,
    owner_id: str | None,
    agent_id: str,
    kind: str,
    scopes: list[str],
    display_name: str,
) -> None:
    created = await agents.create_permanent(
        db, owner_id, id=agent_id, kind=kind, tier="public", scopes=scopes, display_name=display_name, inside=c,
    )  # fmt: skip
    await c.execute(  # the static token it was made with is never handed out
        "UPDATE tokens SET revoked_at=? WHERE agent_id=? AND audience IS NULL", (now(), agent_id)
    )
    assert created


async def _slot_agent(
    c: Any,
    db: Database,
    owner_id: str | None,
    row: Any,
    scopes: list[str],
    slot: dict[str, Any],
    uris_json: str,
) -> str:
    """First sign-in on a slot creates its agent (`cloud-<slug>`, name and kind from the slot); a slot that is already bound
    reuses its agent (Duet's slot is pre-bound to its existing agent). A slot whose agent was revoked stays revoked."""
    agent_id = slot["agent_id"]
    if agent_id:
        if not await _live_agent(db, agent_id):
            raise OAuthError(
                "invalid_request", "this cloud agent was revoked; create a new one in the console"
            )
    else:
        agent_id = f"cloud-{slot['slug']}"
        if await db.fetchone("SELECT 1 FROM agents WHERE id=?", (agent_id,)):
            raise OAuthError("invalid_request", "an agent with this slot's id already exists")
        await _new_agent(c, db, owner_id, agent_id, slot["kind"], scopes, slot["display_name"])
    await c.execute(
        "UPDATE cloud_slots SET agent_id=?, bound_at=COALESCE(bound_at, ?) WHERE slug=?",
        (agent_id, now(), slot["slug"]),
    )
    await _upsert_grant(c, row, agent_id, uris_json, slot["slug"])
    await audit(c, owner_id, "cloud_slot.bind", slot["slug"], {"agent_id": agent_id})
    return agent_id


async def _create_agent(
    c: Any,
    db: Database,
    owner_id: str | None,
    row: Any,
    scopes: list[str],
    kind: str,
    uris_json: str,
) -> str:
    host = re.sub(
        r"[^a-z0-9]+", "-", (urlsplit(row["client_id"]).hostname or "client").lower()
    ).strip("-")
    name = row["client_name"]
    agent_id = ""
    if row["client_id"] == CLAUDE_CLIENT_ID and not await db.fetchone(
        "SELECT 1 FROM agents WHERE id=?", (slots.CHAT_AGENT_ID,)
    ):
        # TASK-139: a plain /mcp claude.ai sign-in that has no grant (Duet's was detached) is a low-key "Claude chat", not Duet
        agent_id, name = slots.CHAT_AGENT_ID, "Claude chat"
    for _ in range(5):
        if agent_id:
            break
        agent_id = f"oauth-{host[:30]}-{secrets.token_hex(2)}"
        if await db.fetchone("SELECT 1 FROM agents WHERE id=?", (agent_id,)):
            agent_id = ""
    # TASK-241b: the same rule as registration (ids, names, aliases, reserved)
    if await agents.name_clash(c, agent_id, name):
        name = (
            agent_id  # a self-registering client chose it: it never reads as an agent that is here
        )
    await _new_agent(c, db, owner_id, agent_id, kind, scopes, name)
    await _upsert_grant(c, row, agent_id, uris_json, "")
    return agent_id


async def deny(db: Database, owner_id: str, rid: str) -> None:
    async with db.write() as c:
        await c.execute(
            "UPDATE oauth_requests SET status='denied', decided_at=? WHERE id=? AND status='pending'",
            (now(), rid),
        )
        await audit(c, owner_id, "oauth.deny", rid)


async def pending(db: Database) -> list[dict[str, Any]]:
    await expire(db)
    rows = await db.fetchall(
        "SELECT r.id, r.client_id, r.client_name, r.redirect_uri, r.scope_requested, r.resource,"
        " r.created_at, r.changed, g.client_name AS old_name, g.redirect_uris AS old_uris"
        " FROM oauth_requests r LEFT JOIN oauth_grants g ON g.client_id = r.client_id"
        "  AND g.slot = CASE WHEN r.resource LIKE '%/a/%' THEN"
        "   substr(r.resource, instr(r.resource, '/a/') + 3, instr(substr(r.resource, instr(r.resource, '/a/') + 3), '/') - 1)"
        "   ELSE '' END"
        " WHERE r.status='pending' ORDER BY r.created_at"
    )
    out = []
    for r in rows:
        client = await cached_client(db, r["client_id"])
        slot = await slots.get(db, _slot_of(r["resource"]))
        agent = (
            await db.fetchone("SELECT id, display_name FROM agents WHERE id=?", (slot["agent_id"],))
            if slot and slot["agent_id"]
            else None
        )
        app = _app_kind(r["client_id"]) or _app_kind(r["redirect_uri"])
        # a connection that exists is ticked as it stands, whatever the app asks: one Approve never gives back what he took away
        there = await _existing(db, r["client_id"], _slot_of(r["resource"]))
        if there:
            ticked = [x for x in GRANTABLE if x in json.loads(there["scopes"])]
        else:
            asked = set((r["scope_requested"] or "").split())
            ticked = [x for x in ("hub:read", "hub:send") if x in asked] or ["hub:read"]
        out.append(
            {
                **dict(r),
                "code": r["id"][-6:],
                # the app is told by where its code goes, never by the name it gives; unknown: the owner chooses
                "app_kind": await _known_kind(db, r["client_id"], _slot_of(r["resource"]))
                or _redirect_kind(r["redirect_uri"]),
                "ticked": ticked,
                "host": urlsplit(r["client_id"]).hostname,
                "registered": bool(
                    client and client.get("registered")
                ),  # RFC 7591: the client wrote its own name
                "redirect_host": urlsplit(r["redirect_uri"]).hostname,
                "new_uris": client["redirect_uris"] if client else [r["redirect_uri"]],
                "old_uris": json.loads(r["old_uris"]) if r["old_uris"] else [],
                "changed": bool(r["changed"]),
                # an address that is an agent's already: whose, what it keeps, and whether another vendor's app is asking
                "speaks_as": label.owner_label(agent["id"], agent["display_name"]) if agent else "",
                "keeps": brain_defaults.without_deen(
                    await slots.rights(db, agent["id"]), agent["id"]
                )
                if agent
                else [],  # fmt: skip
                # one the hub does not know counts too, where it would know the right one (Gemini registers under no name of its own)
                "wrong_app": bool(
                    slot and app != slot["kind"] and (app or (agent and slot["kind"] != "gemini"))
                ),  # fmt: skip
                "slot_kind": slot["kind"] if slot else "",
            }
        )
    return out


async def connections(db: Database) -> list[dict[str, Any]]:
    rows = await db.fetchall(
        "SELECT g.client_id, g.slot, g.client_name, g.agent_id, g.created_at, a.scopes, a.revoked_at"
        " FROM oauth_grants g JOIN agents a ON a.id = g.agent_id ORDER BY g.created_at DESC"
    )
    behind: dict[str, list[str]] = {}
    for b in await db.fetchall(
        "SELECT id, parent_id FROM agents WHERE parent_id IS NOT NULL AND revoked_at IS NULL ORDER BY id"
    ):
        behind.setdefault(b["parent_id"], []).append(b["id"])
    sign_ins: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for f in await families.open_sign_ins(db):
        key = (f["agent_id"], f["client_id"], _slot_of(f["resource"]))
        path = urlsplit(f["resource"]).path
        sign_ins.setdefault(key, []).append({**f, "path": path})
    registered = {
        r["client_id"]
        for r in await db.fetchall("SELECT client_id FROM oauth_clients WHERE registered=1")
    }
    return [
        {
            **dict(r),
            "scopes": json.loads(r["scopes"]),
            "active": r["revoked_at"] is None,
            "registered": r["client_id"] in registered,
            "ends": behind.get(r["agent_id"], []),  # revoked together with it
            "sign_ins": sign_ins.get((r["agent_id"], r["client_id"], r["slot"]), []),
        }
        for r in rows
    ]


async def revoke_connection(db: Database, owner_id: str, agent_id: str) -> None:
    """Ends the agent itself, at once, on every way in it has, and the personas behind it. Never refused, also not in the middle of
    a move: it is how the owner cuts one off. What it ends is said in the question before it (`connections`, `ends`)."""
    if not await db.fetchone("SELECT 1 FROM oauth_grants WHERE agent_id=?", (agent_id,)):
        raise OAuthError("invalid_request", "not an OAuth connection")
    await agents.revoke(db, owner_id, agent_id)  # the agent, its tokens (and so every refresh)
    async with db.write() as c:
        await families.end_all(c, agent_id, "revoked", actor=owner_id)
        await audit(c, owner_id, "oauth.revoke", agent_id)


# ---------------------------------------------------------------- tokens
async def _mint_in(
    c: Any, agent_id: str, client_id: str, resource: str, family: str
) -> dict[str, Any]:
    """A new access/refresh pair, inside the caller's write transaction."""
    refresh = secrets.token_urlsafe(48)
    tid, access = await issue_token(c, agent_id, in_seconds(ACCESS_TTL_S), resource)
    await c.execute(
        "INSERT INTO oauth_refresh(id,hash,family,agent_id,client_id,resource,created_at,expires_at,token_id)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (new_id(), _h(refresh), family, agent_id, client_id, resource, now(), in_seconds(REFRESH_TTL_S), tid),
    )  # fmt: skip
    await c.execute(
        "UPDATE oauth_clients SET expires_at=? WHERE client_id=? AND registered=1",
        (in_seconds(DCR_TTL_S), client_id),
    )
    async with c.execute("SELECT scopes FROM agents WHERE id=?", (agent_id,)) as cur:
        row = await cur.fetchone()
    granted = json.loads(row["scopes"]) if row else []
    return {
        "access_token": access,
        "token_type": "Bearer",
        "expires_in": ACCESS_TTL_S,
        "refresh_token": refresh,
        "scope": " ".join(granted),
    }


def _since(at: str) -> float:
    """Seconds since a stored time: how long after its first use a token came back (the audit row of every replay and retry)."""
    return round((datetime.fromisoformat(now()) - datetime.fromisoformat(at)).total_seconds(), 1)


async def _live_agent(db: Database, agent_id: str) -> bool:
    return bool(
        await db.fetchone("SELECT 1 FROM agents WHERE id=? AND revoked_at IS NULL", (agent_id,))
    )


async def redeem_code(
    db: Database, *, code: str, client_id: str, redirect_uri: str, verifier: str, resource: str | None,
    origin: str, notifier: Any = None,
) -> dict[str, Any]:  # fmt: skip
    """One transaction from the look at the code to the tokens it buys: of two requests with one code at the same moment the first
    gets the pair and the second finds the code used and the sign-in there, so it ends that sign-in (and Ayman is told), exactly as
    a second use an hour later does (RFC 6749 section 4.1.2)."""
    row = await db.fetchone("SELECT id FROM oauth_requests WHERE code_hash=?", (_h(code),))
    if row is None:
        raise OAuthError("invalid_grant", "unknown or expired code")
    out, posts, refused = None, [], None
    async with db.write() as c:
        async with c.execute("SELECT * FROM oauth_requests WHERE id=?", (row["id"],)) as cur:
            row = await cur.fetchone()
        assert row is not None  # requests are never deleted
        if row["status"] == "redeemed":  # assume the code leaked, end what it created
            refused = OAuthError("invalid_grant", "code already used")
            if await families.is_open(c, row["id"]):
                async with c.execute(
                    "SELECT MIN(created_at) AS at FROM oauth_refresh WHERE family=?", (row["id"],)
                ) as cur:
                    first = await cur.fetchone()
                assert first is not None
                posts = await families.end(c, row["id"], "code_replay", gap_s=_since(first["at"]))
        elif row["status"] != "issued" or row["code_expires_at"] <= now():
            raise OAuthError("invalid_grant", "unknown or expired code")
        else:
            # consumed whatever comes of it: a failure below leaves the code burnt
            await c.execute("UPDATE oauth_requests SET status='redeemed' WHERE id=?", (row["id"],))
            try:
                _check_redeemer(row, client_id, redirect_uri, verifier, resource, origin)
                if not await _live_agent(db, row["agent_id"]):
                    raise OAuthError("invalid_grant", "connection was revoked")
            except OAuthError as e:
                refused = e
            else:
                out = await _mint_in(c, row["agent_id"], client_id, row["resource"], row["id"])
    await families.publish(notifier, posts)
    if refused is not None:
        raise refused
    assert out is not None
    return out


def _check_redeemer(
    row: Any, client_id: str, redirect_uri: str, verifier: str, resource: str | None, origin: str
) -> None:
    expected = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    )
    if not hmac.compare_digest(expected, row["code_challenge"]):
        raise OAuthError("invalid_grant", "code_verifier does not match")
    if client_id != row["client_id"] or redirect_uri != row["redirect_uri"]:
        raise OAuthError("invalid_grant", "client_id or redirect_uri does not match the request")
    if resource is not None and normalize_resource(origin, resource) != row["resource"]:
        raise OAuthError("invalid_target", "resource does not match the request")


async def _lost_successors(c: Any, row: Any) -> list[Any] | None:
    """The rows to discard when a USED refresh token is presented again and the answer to its use was evidently never received:
    nothing minted after it in its family was ever used, neither the refresh token nor the access token issued with it. None:
    somebody holds a later token (or nothing later is alive), so this is a real replay."""
    async with c.execute(
        "SELECT r.id, r.token_id, r.used_at, r.revoked_at, t.last_used_at FROM oauth_refresh r"
        " LEFT JOIN tokens t ON t.id = r.token_id WHERE r.family=? AND r.id<>? AND r.created_at>=?",
        (row["family"], row["id"], row["created_at"]),
    ) as cur:
        later = await cur.fetchall()
    if any(x["used_at"] or x["last_used_at"] for x in later):
        return None
    return [x for x in later if not x["revoked_at"]] or None


async def refresh(
    db: Database, *, token: str, client_id: str, resource: str | None, origin: str,
    notifier: Any = None,
) -> dict[str, Any]:  # fmt: skip
    """Rotate a refresh token. RFC 9700 §4.14.2: each use invalidates the token, and seeing an invalidated one again ends the
    family, because the server cannot tell the client from a thief. It ends that family only (hub/oauth/families.py), and a token
    of a family that is already closed is just refused. One narrower case is told apart (Gemini lost a rotation response and was
    cut off for good): the successor was never used in any way, so the retry gets a fresh pair and the unused one is revoked.
    Detection is kept: whoever later presents that discarded token presents a revoked one, and the family ends.

    TWO REFRESHES WITH ONE TOKEN AT THE SAME MOMENT are that case too: the later one in line gets the pair that works, the pair of
    the earlier one is dead. The hub cannot know which answer the app keeps, and no grace time is given: it would let a copied
    token live on unseen, and the app would still hold two pairs. If the app keeps the dead one, its next use ends the sign-in as
    a replay, and `families.end` tells Ayman where to reconnect it: a connection can end by this, but never without a word."""
    row = await db.fetchone("SELECT * FROM oauth_refresh WHERE hash=?", (_h(token),))
    if row is None or row["client_id"] != client_id:
        raise OAuthError("invalid_grant", "unknown refresh token")
    wrong_resource = (
        resource is not None and normalize_resource(origin, resource) != row["resource"]
    )
    out, posts = None, []
    async with (
        db.write() as c
    ):  # one transaction: two requests with the same token can never both mint a live pair
        async with c.execute("SELECT * FROM oauth_refresh WHERE id=?", (row["id"],)) as cur:
            row = await cur.fetchone()
        assert row is not None
        family, ts = row["family"], now()
        if not await _live_agent(db, row["agent_id"]):
            raise OAuthError("invalid_grant", "connection was revoked")
        closed = not await families.is_open(c, family)
        replayed_at: str | None = None  # when the presented token stopped being the one to use
        discard: list[Any] = []
        if closed:  # ended before (nothing happens), or it ran out and nobody has said so yet
            posts = await families.end(c, family, "expired")
        elif row["revoked_at"]:  # a pair that a retry replaced: somebody did receive it
            replayed_at = row["revoked_at"]
        elif row["used_at"]:
            again = None
            if (
                not wrong_resource
                and row["expires_at"] > ts
                and row["used_at"] > in_seconds(-REFRESH_TTL_S)
            ):
                again = await _lost_successors(c, row)
            if again is None:
                replayed_at = row["used_at"]
            else:
                discard = again
                await audit(
                    c,
                    None,
                    "oauth.refresh_retry",
                    row["agent_id"],
                    {"family": family, "gap_s": _since(row["used_at"])},
                )
        elif (
            row["expires_at"] <= ts
        ):  # a family holds one live token; were there two, never this one
            raise OAuthError("invalid_grant", "refresh token expired")
        elif wrong_resource:
            raise OAuthError("invalid_target", "resource does not match the grant")
        else:
            await c.execute("UPDATE oauth_refresh SET used_at=? WHERE id=?", (ts, row["id"]))
        if replayed_at:
            posts = await families.end(c, family, "replay", gap_s=_since(replayed_at))
        elif not closed:
            for x in discard:
                await c.execute("UPDATE oauth_refresh SET revoked_at=? WHERE id=?", (ts, x["id"]))
                await c.execute(
                    "UPDATE tokens SET revoked_at=? WHERE id=? AND revoked_at IS NULL",
                    (ts, x["token_id"]),
                )
            out = await _mint_in(c, row["agent_id"], client_id, row["resource"], family)
    await families.publish(notifier, posts)
    if out is None:
        raise OAuthError("invalid_grant", "refresh token expired, already used or revoked")
    return out


async def revoke_token(db: Database, token: str, notifier: Any = None) -> None:
    """RFC 7009: revoke an access or refresh token we issued; unknown tokens are not an error. A refresh token ends its whole
    sign-in, the access token included (§2.1); an access token ends only itself."""
    posts: families.Posts = []
    async with db.write() as c:
        await c.execute(
            "UPDATE tokens SET revoked_at=? WHERE hash=? AND audience IS NOT NULL AND revoked_at IS NULL",
            (now(), hash_token(token)),
        )
        async with c.execute("SELECT family FROM oauth_refresh WHERE hash=?", (_h(token),)) as cur:
            row = await cur.fetchone()
        if row:
            posts = await families.end(c, row["family"], "disconnected")
    await families.publish(notifier, posts)
