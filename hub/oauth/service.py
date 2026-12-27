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
from typing import Any
from urllib.parse import urlsplit

from hub.agents import brain_defaults, label
from hub.agents import service as agents
from hub.auth import scopes as sc
from hub.auth.audit import audit
from hub.auth.tokens import hash_token, in_seconds, issue_token
from hub.db.conn import Database
from hub.db.util import new_id, now
from hub.messages import attention, system_posts
from hub.oauth import slots

ACCESS_TTL_S = 3600
REFRESH_TTL_S = 30 * 24 * 3600
REQUEST_TTL_S = 600
CODE_TTL_S = 60
MAX_PENDING = 50  # global backstop
MAX_PENDING_PER_CLIENT = 3  # the oldest pending request of the same client is evicted
MAX_PENDING_PER_IP = 5
CLIENT_CACHE_S = 3600
DCR_TTL_S = (
    365 * 24 * 3600
)  # a registered client stays valid this long (unused ones are pruned sooner)
DCR_UNUSED_S = (
    24 * 3600
)  # a registration that never got a grant is dropped after a day once the cap is hit
MAX_REGISTERED = 300  # global cap of registered clients
MAX_REGISTERED_PER_IP = 20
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


CLAUDE_CLIENT_ID = "https://claude.ai/oauth/mcp-oauth-client-metadata"


def _slot_of(resource: str) -> str:
    """The cloud-agent slot a stored resource URL names ('' = the classic /mcp and /brain/mcp)."""
    m = re.search(r"/a/([a-z][a-z0-9-]{1,30})/(?:brain/)?mcp$", resource or "")
    return m.group(1) if m else ""


def auto_kind(client_id: str, allow: list[str] | tuple[str, ...]) -> str | None:
    """The connector kind when `client_id` is on the allow-list (exact URL, https) and its host maps to a known app; else None."""
    if client_id not in allow:
        return None
    u = urlsplit(client_id)
    host = (u.hostname or "").lower()
    if u.scheme != "https" or not host:
        return None
    for suffix, kind in AUTO_KINDS:
        if host == suffix or host.endswith("." + suffix):
            return kind
    return None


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
        await c.execute("DELETE FROM oauth_clients WHERE registered=1 AND expires_at <= ?", (ts,))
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
        client_id = "dcr-" + secrets.token_urlsafe(18)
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
    to present it; public (`none`) and metadata-document clients are identified by PKCE alone."""
    row = await db.fetchone(
        "SELECT auth_method, secret_hash FROM oauth_clients WHERE client_id=? AND registered=1",
        (client_id,),
    )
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
    if kind not in CLIENT_KINDS:
        raise OAuthError("invalid_request", "unknown connector kind")
    granted = checked_grant(scopes)
    await expire(db)
    row = await db.fetchone("SELECT * FROM oauth_requests WHERE id=? AND status='pending'", (rid,))
    if row is None:
        raise OAuthError("invalid_request", "no such pending request")
    if row["changed"] and not confirm_changed:
        raise OAuthError(
            "confirm_required",
            "the client's name or redirect URIs CHANGED since you approved it: tick the confirmation",
        )
    return await _approve_row(db, owner_id, row, granted, kind, "oauth.approve")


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
        s for s in existing if s != brain_defaults.CONTENT
    ]  # added again on approval (the tier ceiling would refuse it here)
    granted = checked_grant(existing or list(AUTO_SCOPES))
    agent_id = await _approve_row(db, None, row, granted, kind, "oauth.auto_approve")
    final = await db.fetchone("SELECT scopes FROM agents WHERE id=?", (agent_id,))
    return {
        "agent_id": agent_id,
        "scopes": json.loads(final["scopes"]) if final else granted,
        "client_name": row["client_name"],
        "client_id": row["client_id"],
        "changed": bool(row["changed"]),
    }


async def _approve_row(
    db: Database, actor: str | None, row: Any, granted: list[str], kind: str, action: str
) -> str:
    slot_slug = _slot_of(row["resource"])
    slot = await slots.get(db, slot_slug) if slot_slug else None
    if (
        slot_slug and slot is None
    ):  # the owner removed nothing, but never mint an identity for an address that is not a slot
        raise OAuthError("invalid_target", "unknown resource")
    grant = await db.fetchone(
        "SELECT g.agent_id FROM oauth_grants g JOIN agents a ON a.id = g.agent_id"
        " WHERE g.client_id=? AND g.slot=? AND a.revoked_at IS NULL",
        (row["client_id"], slot_slug),
    )
    client = await cached_client(db, row["client_id"])
    uris = json.dumps(client["redirect_uris"] if client else [row["redirect_uri"]])
    if (
        slot is not None and not grant
    ):  # TASK-139: the slot's identity is reused by every client that signs in on it
        agent_id = await _slot_agent(db, actor, row, granted, slot, uris)
    elif grant:
        agent_id = grant["agent_id"]
        async with db.write() as c:
            await c.execute(
                "UPDATE agents SET scopes=? WHERE id=?", (json.dumps(granted), agent_id)
            )
            await c.execute(
                "UPDATE oauth_grants SET client_name=?, redirect_uris=?, doc_hash=? WHERE client_id=? AND slot=?",
                (row["client_name"], uris, row["doc_hash"], row["client_id"], slot_slug),
            )
    else:
        agent_id = await _create_agent(db, actor, row, granted, kind, uris)
    # TASK-121: the Brain defaults (content + the configured domains, personal/deen only for HUB_BRAIN_DEEN_AGENTS) on every approval
    granted = brain_defaults.approve_scopes(granted, agent_id, auto=action == "oauth.auto_approve")
    async with db.write() as c:
        await c.execute("UPDATE agents SET scopes=? WHERE id=?", (json.dumps(granted), agent_id))
    async with db.write() as c:
        await c.execute(
            "UPDATE oauth_requests SET status='approved', scopes_granted=?, agent_id=?, decided_at=?"
            " WHERE id=? AND status='pending'",
            (json.dumps(granted), agent_id, now(), row["id"]),
        )
        detail: dict[str, Any] = {"agent_id": agent_id, "scopes": granted}
        if action == "oauth.auto_approve":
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
    db: Database,
    owner_id: str | None,
    agent_id: str,
    kind: str,
    scopes: list[str],
    display_name: str,
) -> None:
    created = await agents.create_permanent(
        db, owner_id, id=agent_id, kind=kind, tier="public", scopes=scopes, display_name=display_name,
    )  # fmt: skip
    async with db.write() as c:  # the static token create_permanent minted is never handed out
        await c.execute(
            "UPDATE tokens SET revoked_at=? WHERE agent_id=? AND audience IS NULL",
            (now(), agent_id),
        )
    assert created


async def _slot_agent(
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
        await _new_agent(db, owner_id, agent_id, slot["kind"], scopes, slot["display_name"])
    async with db.write() as c:
        await c.execute(
            "UPDATE cloud_slots SET agent_id=?, bound_at=COALESCE(bound_at, ?) WHERE slug=?",
            (agent_id, now(), slot["slug"]),
        )
        await _upsert_grant(c, row, agent_id, uris_json, slot["slug"])
        await audit(c, owner_id, "cloud_slot.bind", slot["slug"], {"agent_id": agent_id})
    return agent_id


async def _create_agent(
    db: Database, owner_id: str | None, row: Any, scopes: list[str], kind: str, uris_json: str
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
    async with (
        db.write() as c
    ):  # TASK-241b: the same rule as registration (ids, names, aliases, reserved)
        if await agents.name_clash(c, agent_id, name):
            name = agent_id  # a self-registering client chose it: it never reads as an agent that is here
    await _new_agent(db, owner_id, agent_id, kind, scopes, name)
    async with db.write() as c:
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
        out.append(
            {
                **dict(r),
                "code": r["id"][-6:],
                "host": urlsplit(r["client_id"]).hostname,
                "registered": bool(
                    client and client.get("registered")
                ),  # RFC 7591: the client wrote its own name
                "redirect_host": urlsplit(r["redirect_uri"]).hostname,
                "new_uris": client["redirect_uris"] if client else [r["redirect_uri"]],
                "old_uris": json.loads(r["old_uris"]) if r["old_uris"] else [],
                "changed": bool(r["changed"]),
            }
        )
    return out


async def connections(db: Database) -> list[dict[str, Any]]:
    rows = await db.fetchall(
        "SELECT g.client_id, g.slot, g.client_name, g.agent_id, g.created_at, a.scopes, a.revoked_at,"
        " (SELECT COUNT(*) FROM tokens t WHERE t.agent_id=a.id AND t.audience IS NOT NULL"
        "   AND t.revoked_at IS NULL AND (t.expires_at IS NULL OR t.expires_at > ?)) AS live_tokens"
        " FROM oauth_grants g JOIN agents a ON a.id = g.agent_id ORDER BY g.created_at DESC",
        (now(),),
    )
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
        }
        for r in rows
    ]


async def revoke_connection(db: Database, owner_id: str, agent_id: str) -> None:
    if not await db.fetchone("SELECT 1 FROM oauth_grants WHERE agent_id=?", (agent_id,)):
        raise OAuthError("invalid_request", "not an OAuth connection")
    await agents.revoke(db, owner_id, agent_id)  # the agent, its tokens (and so every refresh)
    async with db.write() as c:
        await c.execute(
            "UPDATE oauth_refresh SET revoked_at=? WHERE agent_id=? AND revoked_at IS NULL",
            (now(), agent_id),
        )
        await audit(c, owner_id, "oauth.revoke", agent_id)


# ---------------------------------------------------------------- tokens
# agent kind -> (vendor name, where Ayman reconnects it): the words of the disconnected alert and of the Agents page
VENDORS = {
    "claude_app": ("Claude", "claude.ai > Settings > Connectors"),
    "chatgpt": ("ChatGPT", "ChatGPT > Settings > Apps & Connectors"),
    "gemini": ("Gemini", "Gemini > Connected apps"),
    "perplexity": ("Perplexity", "Perplexity > Settings > Connectors"),
}


def vendor(kind: str) -> tuple[str, str]:
    return VENDORS.get(kind, ("its app", "that app's connector settings"))


async def _mint_in(
    c: Any, agent_id: str, client_id: str, resource: str, family: str
) -> dict[str, Any]:
    """A new access/refresh pair, inside the caller's write transaction."""
    refresh = secrets.token_urlsafe(48)
    tid, access = await issue_token(c, agent_id, in_seconds(ACCESS_TTL_S))
    await c.execute("UPDATE tokens SET audience=? WHERE id=?", (resource, tid))
    await c.execute(
        "INSERT INTO oauth_refresh(id,hash,family,agent_id,client_id,resource,created_at,expires_at,token_id)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (new_id(), _h(refresh), family, agent_id, client_id, resource, now(), in_seconds(REFRESH_TTL_S), tid),
    )  # fmt: skip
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


async def _revoke_chain(
    db: Database, agent_id: str, family: str | None, notifier: Any = None
) -> None:
    """Replay/reuse detected: kill the refresh chain and every OAuth access token of the agent, and tell Ayman (once per
    family). A family already killed this way has nothing left to protect: presenting one of its tokens again is only refused,
    so a client retrying a dead token cannot also end the connection Ayman has made since."""
    ts = now()
    seq = ops_seq = None
    async with db.write() as c:
        async with c.execute(
            "SELECT 1 FROM audit_log WHERE action='oauth.replay' AND target=? AND json_extract(detail,'$.family')=?",
            (agent_id, family),
        ) as cur:
            if await cur.fetchone() is not None:
                return
        refreshes = await c.execute(
            "UPDATE oauth_refresh SET revoked_at=? WHERE agent_id=? AND revoked_at IS NULL",
            (ts, agent_id),
        )
        access = await c.execute(
            "UPDATE tokens SET revoked_at=? WHERE agent_id=? AND audience IS NOT NULL AND revoked_at IS NULL",
            (ts, agent_id),
        )
        await audit(c, None, "oauth.replay", agent_id, {"family": family})
        async with c.execute(
            "SELECT display_name, kind FROM agents WHERE id=? AND revoked_at IS NULL", (agent_id,)
        ) as cur:
            agent = await cur.fetchone()
        if agent is not None and (refreshes.rowcount or access.rowcount):
            app, where = vendor(agent["kind"])
            name = label.plain(agent["display_name"] or "") or agent_id
            seq = await system_posts.dispatch_owner(
                c,
                f"{name} ({app}, {agent_id}) was disconnected from the hub: an old sign-in token was used again. "
                f"Reconnect the Agent Hub connector in {where}.",
                {"alert": f"oauth-disconnected:{family}"},
                cls=attention.INTERRUPT,
            )
            ops_seq = await system_posts.insert_shared(c, "connector_disconnected")
    await system_posts.published(notifier, system_posts.OWNER_ROOM, seq)
    await system_posts.published(notifier, system_posts.OPS_ROOM, ops_seq)


async def _live_agent(db: Database, agent_id: str) -> bool:
    return bool(
        await db.fetchone("SELECT 1 FROM agents WHERE id=? AND revoked_at IS NULL", (agent_id,))
    )


async def redeem_code(
    db: Database, *, code: str, client_id: str, redirect_uri: str, verifier: str, resource: str | None,
    origin: str, notifier: Any = None,
) -> dict[str, Any]:  # fmt: skip
    row = await db.fetchone("SELECT * FROM oauth_requests WHERE code_hash=?", (_h(code),))
    if row is None:
        raise OAuthError("invalid_grant", "unknown or expired code")
    if row["status"] == "redeemed":  # a second redemption: assume the code leaked
        await _revoke_chain(db, row["agent_id"], row["id"], notifier)
        raise OAuthError("invalid_grant", "code already used")
    async with db.write() as c:  # consume first: any failure below leaves the code burnt
        cur = await c.execute(
            "UPDATE oauth_requests SET status='redeemed' WHERE id=? AND status='issued'"
            " AND code_expires_at > ?",
            (row["id"], now()),
        )
        won = cur.rowcount == 1
    if not won:
        raise OAuthError("invalid_grant", "unknown or expired code")
    expected = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    )
    if not hmac.compare_digest(expected, row["code_challenge"]):
        raise OAuthError("invalid_grant", "code_verifier does not match")
    if client_id != row["client_id"] or redirect_uri != row["redirect_uri"]:
        raise OAuthError("invalid_grant", "client_id or redirect_uri does not match the request")
    if resource is not None and normalize_resource(origin, resource) != row["resource"]:
        raise OAuthError("invalid_target", "resource does not match the request")
    if not await _live_agent(db, row["agent_id"]):
        raise OAuthError("invalid_grant", "connection was revoked")
    async with db.write() as c:
        return await _mint_in(c, row["agent_id"], client_id, row["resource"], row["id"])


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
    """Rotate a refresh token. RFC 9700 §4.14.2: each use invalidates the token, and seeing an invalidated one again revokes
    the chain, because the server cannot tell the client from a thief. One narrower case is told apart (Gemini lost a rotation
    response and was cut off for good): the successor was never used in any way, so the retry gets a fresh pair and the unused
    one is revoked. Detection is kept: whoever later presents that discarded token presents a revoked one, and the chain dies."""
    row = await db.fetchone("SELECT * FROM oauth_refresh WHERE hash=?", (_h(token),))
    if row is None or row["client_id"] != client_id:
        raise OAuthError("invalid_grant", "unknown refresh token")
    wrong_resource = (
        resource is not None and normalize_resource(origin, resource) != row["resource"]
    )
    live = await _live_agent(db, row["agent_id"])
    out = None
    async with (
        db.write() as c
    ):  # one transaction: two requests with the same token can never both mint a live pair
        async with c.execute("SELECT * FROM oauth_refresh WHERE id=?", (row["id"],)) as cur:
            row = await cur.fetchone()
        assert row is not None
        ts = now()
        discard: list[Any] | None = None
        if not row["revoked_at"] and row["used_at"]:
            if (
                live
                and not wrong_resource
                and row["expires_at"] > ts
                and row["used_at"] > in_seconds(-REFRESH_TTL_S)
            ):
                discard = await _lost_successors(c, row)
        elif not row["revoked_at"]:
            if row["expires_at"] <= ts or not live:
                raise OAuthError("invalid_grant", "refresh token expired or connection revoked")
            if wrong_resource:
                raise OAuthError("invalid_target", "resource does not match the grant")
            await c.execute("UPDATE oauth_refresh SET used_at=? WHERE id=?", (ts, row["id"]))
            discard = []
        if discard is not None:
            for x in discard:
                await c.execute("UPDATE oauth_refresh SET revoked_at=? WHERE id=?", (ts, x["id"]))
                await c.execute(
                    "UPDATE tokens SET revoked_at=? WHERE id=? AND revoked_at IS NULL",
                    (ts, x["token_id"]),
                )
            if discard:
                await audit(
                    c, None, "oauth.refresh_retry", row["agent_id"], {"family": row["family"]}
                )
            out = await _mint_in(c, row["agent_id"], client_id, row["resource"], row["family"])
    if out is None:  # reuse of a rotated or revoked token: the chain is compromised
        await _revoke_chain(db, row["agent_id"], row["family"], notifier)
        raise OAuthError("invalid_grant", "refresh token already used or revoked")
    return out


async def revoke_token(db: Database, token: str) -> None:
    """RFC 7009: revoke an access or refresh token we issued; unknown tokens are not an error."""
    ts = now()
    async with db.write() as c:
        await c.execute(
            "UPDATE tokens SET revoked_at=? WHERE hash=? AND audience IS NOT NULL AND revoked_at IS NULL",
            (ts, hash_token(token)),
        )
        async with c.execute(
            "SELECT agent_id, family FROM oauth_refresh WHERE hash=?", (_h(token),)
        ) as cur:
            row = await cur.fetchone()
        if row:
            await c.execute(
                "UPDATE oauth_refresh SET revoked_at=? WHERE family=? AND revoked_at IS NULL",
                (ts, row["family"]),
            )
