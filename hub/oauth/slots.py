"""TASK-139: cloud-agent slots. One slot = one address (`/a/<slug>/mcp`, `/a/<slug>/brain/mcp`) = one hub identity.

Only the owner creates slots (console Security > Connections, or `hub slot create` on the Mini), so nobody can mint an identity by inventing a URL: an unknown slug
is a 404 everywhere. The first approved OAuth sign-in on a slot creates its agent (`cloud-<slug>`); later sign-ins reuse it."""

from __future__ import annotations

import re
from typing import Any

from hub.agents import door
from hub.agents.label import owner_label
from hub.auth.audit import audit
from hub.db.conn import Database
from hub.db.util import now
from hub.oauth import families

SLUG = re.compile(r"^[a-z][a-z0-9-]{1,30}$")
KINDS = ("claude_app", "chatgpt", "gemini", "perplexity")
RESERVED = ("mcp", "brain", "oauth", "a", "dashboard", "os")
CHAT_AGENT_ID = "oauth-claude-ai-chat"  # the low-key identity a plain /mcp claude.ai sign-in gets once Duet's old grant is detached


class SlotError(ValueError):
    pass


def slot_path(slug: str, brain: bool = False) -> str:
    return f"/a/{slug}/brain/mcp" if brain else f"/a/{slug}/mcp"


def connector_url(origin: str, slug: str) -> str:
    return origin + slot_path(slug)


def slot_of(origin: str, resource: str) -> str:
    """The slug a resource URL names ('' for /mcp and /brain/mcp)."""
    m = re.fullmatch(re.escape(origin) + r"/a/([a-z][a-z0-9-]{1,30})/(?:brain/)?mcp", resource)
    return m.group(1) if m else ""


async def get(db: Database, slug: str) -> dict[str, Any] | None:
    if not SLUG.fullmatch(slug or ""):
        return None
    row = await db.fetchone("SELECT * FROM cloud_slots WHERE slug=?", (slug,))
    return dict(row) if row else None


async def create(
    db: Database, owner_id: str, name: str, kind: str, slug: str | None = None
) -> dict[str, Any]:
    name = " ".join("".join(ch for ch in (name or "") if ch.isprintable()).split())[:60]
    if not name:
        raise SlotError("give the cloud agent a name")
    if kind not in KINDS:
        raise SlotError("unknown kind")
    slug = (slug or re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:31]).strip("-")
    if slug and not slug[0].isalpha():
        slug = "agent-" + slug
    slug = slug[:31].rstrip("-")
    if not SLUG.fullmatch(slug) or slug in RESERVED:
        raise SlotError("the name needs 2-31 letters, digits or dashes, starting with a letter")
    async with db.write() as c:
        async with c.execute("SELECT 1 FROM cloud_slots WHERE slug=?", (slug,)) as cur:
            if await cur.fetchone():
                raise SlotError(f"a cloud agent called '{slug}' already exists")
        if why := await door.refusal(
            c, f"cloud-{slug}"
        ):  # DOOR-ID-NEUTRAL: the id its sign-in makes
            raise SlotError(why)
        await c.execute(
            "INSERT INTO cloud_slots(slug, display_name, kind, created_at) VALUES (?,?,?,?)",
            (slug, name, kind, now()),
        )
        await audit(c, owner_id, "cloud_slot.create", slug, {"kind": kind})
    return {"slug": slug, "display_name": name, "kind": kind}


async def listing(db: Database, origin: str) -> list[dict[str, Any]]:
    rows = await db.fetchall(
        "SELECT s.slug, s.display_name, s.kind, s.agent_id, s.created_at, s.bound_at, a.revoked_at,"
        " (SELECT MAX(t.last_used_at) FROM tokens t WHERE t.agent_id = s.agent_id AND t.audience LIKE ?) AS last_used,"
        " (SELECT COUNT(*) FROM oauth_grants g WHERE g.agent_id = s.agent_id AND g.slot = '') AS legacy_grants"
        " FROM cloud_slots s LEFT JOIN agents a ON a.id = s.agent_id ORDER BY s.created_at, s.slug",
        (origin + "/a/%",),
    )
    return [
        {**dict(r), "label": owner_label(r["agent_id"] or r["slug"], r["display_name"]),
         "url": connector_url(origin, r["slug"]),
         "brain_url": origin + slot_path(r["slug"], True),
         "active": r["agent_id"] is not None and r["revoked_at"] is None}
        for r in rows
    ]  # fmt: skip


async def finish_move(db: Database, owner_id: str, slug: str, notifier: Any = None) -> int:
    """Detach the slot's agent from its OLD /mcp grant(s) (client_id, slot ''), and end that agent's /mcp and /brain/mcp tokens and
    refresh chains. Slot sign-ins keep working. The next plain /mcp sign-in of that client creates a NEW low-key identity.
    Returns the number of detached grants. Never automatic: the owner presses it after testing the new address."""
    slot = await get(db, slug)
    if slot is None or not slot["agent_id"]:
        raise SlotError("this cloud agent is not bound to an identity yet")
    agent_id, ts = slot["agent_id"], now()
    async with db.write() as c:
        cur = await c.execute("DELETE FROM oauth_grants WHERE agent_id=? AND slot=''", (agent_id,))
        n = cur.rowcount
        await c.execute(
            "UPDATE tokens SET revoked_at=? WHERE agent_id=? AND audience IS NOT NULL AND audience NOT LIKE '%/a/%'"
            " AND revoked_at IS NULL",
            (ts, agent_id),
        )
        posts = await families.end_all(c, agent_id, "superseded", actor=owner_id, plain_only=True)
        await audit(
            c, owner_id, "cloud_slot.finish_move", slug, {"agent_id": agent_id, "detached": n}
        )
    await families.publish(notifier, posts)
    return n
