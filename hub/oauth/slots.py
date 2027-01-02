"""TASK-139: cloud-agent slots. One slot = one address (`/a/<slug>/mcp`, `/a/<slug>/brain/mcp`) = one hub identity.

Only the owner creates slots (console Security > Connections, or `hub slot create` on the Mini), so nobody can mint an identity by inventing a URL: an unknown slug
is a 404 everywhere. The first approved OAuth sign-in on a slot creates its agent (`cloud-<slug>`); later sign-ins reuse it. A slot can also be made for
an agent that is already here (`create_for`)."""

from __future__ import annotations

import json
import re
from typing import Any

from hub.agents import door, personas
from hub.agents.label import owner_label, plain
from hub.auth.audit import audit
from hub.config import get_settings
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


def slug_of(resource: str | None) -> str:
    """The slug in a stored resource URL ('' = the classic /mcp and /brain/mcp)."""
    m = re.search(r"/a/([a-z][a-z0-9-]{1,30})/(?:brain/)?mcp$", resource or "")
    return m.group(1) if m else ""


# ---------------------------------------------------------------- an address for an agent that is already here
# The move of a persona, or of an agent on a plain connector, to its own address, in three steps that only the owner can take:
# `create_for` gives it the address, he signs in on it from the app (approved by him: `needs_owner`), and `finish_move` retires the
# old way in, which is refused until the agent has really called through the new address. Until then nothing about the old way
# changes, and `close` takes the address back. No state of its own: every question is answered from the grants, the sign-ins and the
# persona's row; only "has it called?" had no record, and is noted by `called`.
CALL = "slot_call:"  # hub_state: the last sign-in on the address and what came through it
WORDS = {
    "new": "not signed in yet",
    "made": "the address is ready, nobody has signed in on it yet",
    "waiting": "a sign-in is waiting for your approval",
    "ended": "its sign-in on the new address has ended: connect it again in the app",
    "signed_in": "signed in, but the agent has not called through it yet: ask it in its chat to call whoami",
    "unnamed": "a chat has called through it without saying which agent it is",
    "works": "new connection works",
    "done": "its own address",
    "revoked": "revoked",
}
OLD = {  # what the old way in does while a move is under way
    True: "The old connection keeps working.",
    False: "The old connection has no sign-in left: the new address is the only way in now.",
}


async def rights(db: Database, agent_id: str) -> list[str]:
    """What a sign-in on this agent's own address may do: what the agent may, and while it is still a persona never more than its
    connector has right now (as on every call through that one, hub/agents/personas.py)."""
    row = await db.fetchone(
        "SELECT a.scopes, d.scopes AS door FROM agents a LEFT JOIN personas p ON p.agent_id=a.id AND p.revoked_at IS NULL"
        " LEFT JOIN agents d ON d.id=p.door_id WHERE a.id=?",
        (agent_id,),
    )
    if row is None:
        return []
    held = json.loads(row["scopes"])
    most = held if row["door"] is None else json.loads(row["door"])
    return [s for s in held if s in most]


async def _keep_to_door(c: Any, db: Database, agent_id: str) -> None:
    await c.execute(
        "UPDATE agents SET scopes=? WHERE id=?",
        (json.dumps(await rights(db, agent_id)), agent_id),
    )


async def create_for(db: Database, owner_id: str, agent_id: str) -> dict[str, Any]:
    """An address for an agent that exists. It keeps its id, name, rooms, tasks, history, unread mail, scopes and wake: the address is
    one more way in to the same agent. Changes nothing about the way it speaks today."""
    async with db.write() as c:
        agent = await db.fetchone(
            "SELECT a.id, a.display_name, a.kind, a.trust_tier, p.door_id,"
            " EXISTS (SELECT 1 FROM oauth_grants g WHERE g.agent_id=a.id AND g.slot='') AS plain FROM agents a"
            " LEFT JOIN personas p ON p.agent_id=a.id AND p.revoked_at IS NULL"
            " WHERE a.id=? AND a.revoked_at IS NULL",
            (agent_id,),
        )
        if agent is None or agent["kind"] not in KINDS or agent["trust_tier"] != "public":
            raise SlotError("only a live agent of a cloud chat app can have an address of its own")
        have = await db.fetchone("SELECT slug FROM cloud_slots WHERE agent_id=?", (agent_id,))
        if have:
            raise SlotError(f"it already has one: {slot_path(have['slug'])}")
        if not (agent["door_id"] or agent["plain"]):
            raise SlotError("it has never signed in through an app: there is no connection to move")
        if agent["plain"] and get_settings().oauth_split_shared:
            raise SlotError(
                "HUB_OAUTH_SPLIT_SHARED is on: it would take the old connector away from this agent at the first sign-in on the new "
                "address. Switch it off until the move is finished"
            )
        name = personas.unlabelled(agent["display_name"] or agent_id)
        stem = re.sub(r"[^a-z0-9]+", "-", (agent_id if agent["door_id"] else name).lower())
        stem = stem.strip("-")[:25].rstrip("-")
        if not SLUG.fullmatch(stem) or stem in RESERVED:
            stem = "agent"
        slug = stem
        for n in range(2, 100):
            if not await db.fetchone("SELECT 1 FROM cloud_slots WHERE slug=?", (slug,)):
                break
            slug = f"{stem}-{n}"
        await c.execute(
            "INSERT INTO cloud_slots(slug, display_name, kind, agent_id, created_at, owner_approves) VALUES (?,?,?,?,?,1)",
            (slug, name[:60], agent["kind"], agent_id, now()),
        )
        if agent["door_id"]:
            await _keep_to_door(c, db, agent_id)
            # CHAT-NAMES: an address of its own is "keep": a name given "for now" has no end date any more
            await c.execute("UPDATE agents SET expires_at=NULL WHERE id=?", (agent_id,))
        await audit(
            c, owner_id, "cloud_slot.create", slug, {"kind": agent["kind"], "agent_id": agent_id}
        )
    return {"slug": slug, "display_name": name, "kind": agent["kind"]}


def needs_owner(slot: dict[str, Any] | None, kind: str) -> bool:
    """A sign-in on an agent's address that is the owner's to approve, allow-listed app or not, because whoever signs in there gets
    that agent's mail and speaks in its name. On an address made for an agent that was here before (`create_for`): every one, for good.
    The allow-list names the app, not the person, and the address follows from the agent's id, so a stranger's account with the same
    app could ask there. (A refresh is no sign-in: it goes on without him.) On the other addresses: one from another vendor's app
    (`kind`) than the address was made for, and the first one where the agent was put in beforehand."""
    return bool(
        slot
        and slot["agent_id"]
        and (slot["owner_approves"] or not slot["bound_at"] or slot["kind"] != kind)
    )


async def called(
    db: Database, audience: str | None, token_id: str, *, named: bool = False, other: str = ""
) -> None:
    """A hub tool call came through an address of its own. `named`: it said it is this agent (the line in a persona's Instructions).
    `other`: it was refused, because it said it is another one. Kept per sign-in, so an old one's calls prove nothing for a new one.
    Written once per access token (an hour), or when it says something new."""
    if not (slug := slug_of(audience)):
        return
    key = CALL + slug

    async def note() -> dict[str, Any]:
        row = await db.fetchone("SELECT value FROM hub_state WHERE key=?", (key,))
        return json.loads(row["value"]) if row else {}

    def new(had: dict[str, Any]) -> bool:
        said = had.get("other") == other if other else had.get("called")
        return not (had.get("token") == token_id and said and (had.get("named") or not named))

    if not new(await note()):
        return
    async with db.write() as c:
        had = await note()
        row = await db.fetchone("SELECT family FROM oauth_refresh WHERE token_id=?", (token_id,))
        if row is None or not new(had):
            return
        if had.get("family") != row["family"]:
            had = {"family": row["family"]}
        if (
            had.get("token") != token_id
        ):  # once an hour: a chat that was switched off since is no longer named
            had.pop("other", None)
        had["token"] = token_id
        if other:
            had["other"] = other
        else:
            had |= {"called": had.get("called") or now(), "named": bool(had.get("named") or named)}
        await c.execute(
            "INSERT INTO hub_state(key, value, updated_at, updated_by) VALUES (?,?,?,'slots')"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, json.dumps(had), now()),
        )


_ON_SLOT = "resource LIKE '%/a/' || s.slug || '/mcp'"
_LIVE = families.LIVE.replace("?", ":now")
_LISTING = (
    "SELECT s.slug, s.display_name, s.kind, s.agent_id, s.created_at, s.bound_at, s.owner_approves, a.revoked_at,"
    " (SELECT MAX(t.last_used_at) FROM tokens t WHERE t.agent_id = s.agent_id AND t.audience LIKE :own) AS last_used,"
    " (SELECT COUNT(*) FROM oauth_grants g WHERE g.agent_id = s.agent_id AND g.slot = '') AS legacy_grants,"
    " (SELECT group_concat(g.client_name, ', ') FROM oauth_grants g WHERE g.slot = s.slug) AS apps,"
    " (SELECT group_concat(b.agent_id, ', ') FROM personas b WHERE b.door_id = s.agent_id AND b.revoked_at IS NULL) AS behind,"
    " p.door_id, p.last_used_at AS old_used, h.value AS note,"
    f" EXISTS (SELECT 1 FROM oauth_refresh r WHERE r.agent_id = s.agent_id AND r.{_ON_SLOT} AND {_LIVE}) AS signed_in,"
    f" EXISTS (SELECT 1 FROM oauth_refresh r WHERE r.agent_id = s.agent_id AND r.{_ON_SLOT} AND r.created_at >= s.created_at)"
    " AS was_in,"
    f" EXISTS (SELECT 1 FROM oauth_refresh r WHERE r.family = json_extract(h.value, '$.family') AND {_LIVE}) AS note_live,"
    # the old way in: its connector's sign-ins for a persona, its own on the plain address for the others; or a token of its own
    " (EXISTS (SELECT 1 FROM oauth_refresh r WHERE r.agent_id = COALESCE(p.door_id, s.agent_id)"
    f" AND (p.door_id IS NOT NULL OR r.resource NOT LIKE '%/a/%') AND {_LIVE})"
    " OR EXISTS (SELECT 1 FROM tokens t WHERE t.agent_id = COALESCE(p.door_id, s.agent_id) AND t.audience IS NULL"
    " AND t.revoked_at IS NULL AND (t.expires_at IS NULL OR t.expires_at > :now))) AS old_works,"
    f" EXISTS (SELECT 1 FROM oauth_requests q WHERE q.status = 'pending' AND q.expires_at > :now AND q.{_ON_SLOT}) AS waiting"
    " FROM cloud_slots s LEFT JOIN agents a ON a.id = s.agent_id"
    " LEFT JOIN personas p ON p.agent_id = s.agent_id AND p.revoked_at IS NULL"
    f" LEFT JOIN hub_state h ON h.key = '{CALL}' || s.slug"
)


def _state(r: Any, note: dict[str, Any]) -> str:
    """Where a move stands. `done`, `new` and `revoked`: there is no old way in beside this address."""
    if r["revoked_at"]:
        return "revoked"
    if not (r["door_id"] or r["legacy_grants"]):
        return "done" if r["agent_id"] else "new"
    if r["note_live"] and note.get("called"):
        # a persona's chat was told to say its name: without it this may be any chat that has the new connector switched on
        return "works" if note["named"] or not r["door_id"] else "unnamed"
    if r["waiting"]:
        return "waiting"
    # not `bound_at`: the Brain address may have been approved first, and nobody has signed in on this one yet
    return "signed_in" if r["signed_in"] else "ended" if r["was_in"] else "made"


async def listing(
    db: Database, origin: str, *, slug: str | None = None, agent_id: str | None = None
) -> list[dict[str, Any]]:
    rows = await db.fetchall(
        _LISTING
        + " WHERE (:slug IS NULL OR s.slug = :slug) AND (:agent IS NULL OR s.agent_id = :agent)"
        " ORDER BY s.created_at, s.slug",
        {"own": origin + "/a/%", "now": now(), "slug": slug, "agent": agent_id},
    )
    out = []
    for r in rows:
        note = json.loads(r["note"]) if r["note"] else {}
        state = _state(r, note)
        out.append(
            {
                **{k: r[k] for k in r.keys() if k not in ("note", "note_live", "was_in")},
                "label": owner_label(r["agent_id"] or r["slug"], r["display_name"]),
                "apps": plain(", ".join(dict.fromkeys((r["apps"] or "").split(", "))), 120),
                "url": connector_url(origin, r["slug"]),
                "brain_url": origin + slot_path(r["slug"], True),
                "active": r["agent_id"] is not None and r["revoked_at"] is None,
                "state": state,
                "words": WORDS[state],
                "old_words": OLD[bool(r["old_works"])],
                "moving": state not in ("new", "done", "revoked"),
                "called": note.get("called") if r["note_live"] else None,
                "other": note.get("other") if r["note_live"] else None,
            }
        )
    return out


async def _moving(db: Database, slug: str) -> dict[str, Any]:
    """The slot of an agent that still has its old way in. For use inside a write, so that it is so when it is acted on."""
    found = await listing(db, "", slug=slug)
    if not found or not found[0]["agent_id"]:
        raise SlotError("this cloud agent is not bound to an identity yet")
    if not found[0]["moving"]:
        raise SlotError(
            "there is no move to finish or to take back: this address is its only connection"
        )
    return found[0]


async def _drop_requests(c: Any, agent_id: str, resource: str) -> None:
    """An approved sign-in whose code was not redeemed yet would open a way in that has just been closed."""
    await c.execute(
        "UPDATE oauth_requests SET status='expired' WHERE status IN ('approved','issued') AND agent_id=? AND resource "
        + resource,
        (agent_id,),
    )


async def _shared_mark(c: Any, slot: dict[str, Any]) -> None:
    """What a persona sent while both ways in were open carries the new address's mark, whichever way it came (the mark is taken from
    the grants, migration 031), and until now "persona of" stood beside it. That goes, so those messages get the connector's mark:
    another chat behind it may have written them."""
    if slot["door_id"]:
        await c.execute(
            "UPDATE messages SET via_client=(SELECT MIN(client_id) FROM oauth_grants WHERE agent_id=:door),"
            " via_slots=(SELECT COALESCE(group_concat(slot, ','), '') FROM oauth_grants WHERE agent_id=:door)"
            # one grant for each time the app was added (Gemini): "alfred,alfred"
            " WHERE sender_id=:agent AND REPLACE(via_slots || ',', :slug || ',', '')=''",
            {"door": slot["door_id"], "agent": slot["agent_id"], "slug": slot["slug"]},
        )


def not_yet(slot: dict[str, Any]) -> str:
    """Why the old way in cannot be retired now; '' when it can."""
    if not slot["moving"]:
        return "there is no move to finish: this address is its only connection"
    return "" if slot["state"] == "works" else f"not yet: {slot['words']}. {slot['old_words']}"


async def finish_move(db: Database, owner_id: str, slug: str, notifier: Any = None) -> int:
    """Retire the old way in of a slot's agent. Refused until the agent has called through its own address. Never automatic.

    On a plain connector: detach the OLD /mcp grant(s) (client_id, slot '') and end that agent's /mcp and /brain/mcp tokens and refresh
    chains; the next plain /mcp sign-in of that client creates a NEW low-key identity. A persona: it is one no longer (its row goes;
    the audit log keeps whose it was), so the shared connector cannot name it; that connector and its other personas are not touched.
    Returns the number of detached grants (a persona: 1)."""
    async with db.write() as c:
        slot = await _moving(db, slug)
        if why := not_yet(slot):
            raise SlotError(why)
        agent_id = slot["agent_id"]
        if slot["door_id"]:
            await _shared_mark(c, slot)
            await _keep_to_door(c, db, agent_id)
            await personas.stays_shared(c, slot["door_id"])
            await c.execute("DELETE FROM personas WHERE agent_id=?", (agent_id,))
            named = await db.fetchone("SELECT display_name FROM agents WHERE id=?", (agent_id,))
            assert named is not None
            # revoking the connector it came from must not take it along
            await c.execute(
                "UPDATE agents SET parent_id=NULL, display_name=? WHERE id=?",
                (personas.unlabelled(named["display_name"]), agent_id),
            )
            n, posts = 1, []
        else:
            if slot["behind"]:
                raise SlotError(
                    f"these still speak through the old connector: {slot['behind']}. Give them their own address first, or revoke them"
                )
            cur = await c.execute(
                "DELETE FROM oauth_grants WHERE agent_id=? AND slot=''", (agent_id,)
            )
            n = cur.rowcount
            await c.execute(
                "UPDATE tokens SET revoked_at=? WHERE agent_id=? AND audience IS NOT NULL AND audience NOT LIKE '%/a/%'"
                " AND revoked_at IS NULL",
                (now(), agent_id),
            )
            await _drop_requests(c, agent_id, "NOT LIKE '%/a/%'")
            posts = await families.end_all(c, agent_id, "superseded", actor=owner_id, slot="")
        await audit(
            c, owner_id, "cloud_slot.finish_move", slug,
            {"agent_id": agent_id, "detached": n, "door": slot["door_id"]},
        )  # fmt: skip
    await families.publish(notifier, posts)
    return n


async def close(db: Database, owner_id: str, slug: str, notifier: Any = None) -> None:
    """The way back while the old way in still works: the address is gone, with every sign-in on it. The agent is not touched."""
    async with db.write() as c:
        slot = await _moving(db, slug)
        agent_id = slot["agent_id"]
        await _shared_mark(c, slot)
        posts = await families.end_all(c, agent_id, "closed", actor=owner_id, slot=slug)
        await c.execute(
            "UPDATE tokens SET revoked_at=? WHERE agent_id=? AND audience LIKE ? AND revoked_at IS NULL",
            (now(), agent_id, f"%/a/{slug}/%"),
        )
        await _drop_requests(c, agent_id, f"LIKE '%/a/{slug}/%'")
        await c.execute(
            "UPDATE oauth_requests SET status='denied', decided_at=? WHERE status='pending' AND resource LIKE ?",
            (now(), f"%/a/{slug}/%"),
        )
        await c.execute("DELETE FROM oauth_grants WHERE slot=?", (slug,))
        await c.execute("DELETE FROM hub_state WHERE key=?", (CALL + slug,))
        await c.execute("DELETE FROM cloud_slots WHERE slug=?", (slug,))
        await audit(c, owner_id, "cloud_slot.close", slug, {"agent_id": agent_id})
    await families.publish(notifier, posts)
