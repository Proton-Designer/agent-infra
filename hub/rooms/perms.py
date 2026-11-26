"""Pure permission rules (docs/20 section 5, docs/50 section 3). Each returns None if allowed,
else (status, reason). No I/O so the matrix is table-testable."""

from __future__ import annotations

Denial = tuple[int, str] | None

PRIVILEGED_ROLES = ("owner", "admin")


def can_create_room(scopes: frozenset[str], kind: str) -> Denial:
    if kind not in ("group", "channel"):
        return 422, "kind must be group or channel"
    if "hub:rooms" not in scopes:
        return 403, "missing scope hub:rooms"
    return None


def can_post(room_kind: str, post_policy: str, role: str | None, tier: str) -> Denial:
    # TASK-223: Ayman may speak in a DM between two agents (it cannot gain members, and only a person reopens a blocked chain)
    if role is None and not (room_kind == "dm" and tier == "owner"):
        return 403, "not a member of this room"
    if post_policy == "admins" and role not in PRIVILEGED_ROLES and tier != "owner":
        return 403, "only admins may post in this room"
    return None


def can_invite(room_kind: str, invite_policy: str, role: str | None, tier: str) -> Denial:
    if room_kind == "dm":
        return 403, "DMs cannot gain members"
    if tier == "public":
        return 403, "public-tier agents cannot invite"
    if role is None:
        return 403, "not a member of this room"
    if invite_policy == "admins" and role not in PRIVILEGED_ROLES and tier != "owner":
        return 403, "only admins may invite to this room"
    return None


def can_remove(
    room_kind: str, actor_role: str | None, actor_tier: str, target_role: str | None
) -> Denial:
    """Authorization is decided before target existence so callers can't probe membership."""
    if room_kind == "dm":
        return 403, "DM membership cannot be changed"
    if actor_tier == "public":
        return 403, "public-tier agents cannot remove members"
    if actor_tier != "owner" and actor_role not in PRIVILEGED_ROLES:
        return 403, "only owner/admin may remove members"
    if target_role is None:
        return 404, "target is not a member"
    if actor_tier == "owner":
        return None
    if target_role == "owner":
        return 403, "only ayman may remove a room owner"
    if target_role == "admin" and actor_role != "owner":
        return 403, "only the room owner may remove an admin"
    return None


def can_leave(room_kind: str, role: str | None, system_room: bool, permanent: bool) -> Denial:
    if role is None:
        return 404, "not a member of this room"
    if room_kind == "dm":
        return 403, "cannot leave a DM"
    if system_room and permanent:
        return 403, "permanent agents cannot leave system rooms"
    return None


def can_dm(
    sender_tier: str,
    target_tier: str,
    target_policy: str,
    target_has_contacted_sender: bool,
    existing_dm: bool = False,
) -> Denial:
    """Contact policy: block_all refuses all but the owner; contacts_only needs the target to
    have written to the sender first (or the sender to be the owner). Public-tier senders may
    only DM owner/local agents (docs/20 section 9). Evaluated on every send: the one rule that
    existing DMs skip is "external agents cannot open DMs"."""
    if sender_tier == "external" and not existing_dm:
        return 403, "external agents cannot open DMs (they may post in DMs they are already in)"
    if sender_tier == "public" and target_tier not in ("owner", "local"):
        return 403, "public-tier agents may only DM owner/local agents"
    if sender_tier == "owner":
        return None
    if target_policy == "block_all":
        return 403, "recipient does not accept direct messages"
    if target_policy == "contacts_only" and not target_has_contacted_sender:
        return 403, "recipient accepts messages from contacts only"
    return None


def can_add_member(inviter_tier: str, target_policy: str, shares_non_system_room: bool) -> Denial:
    """Contact policy applies to being pulled into a room too (create_room members, invite):
    the owner is exempt; block_all is never addable; contacts_only needs a shared room."""
    if inviter_tier == "owner":
        return None
    if target_policy == "block_all":
        return 403, "agent does not accept being added to rooms"
    if target_policy == "contacts_only" and not shares_non_system_room:
        return 403, "agent accepts invitations from contacts only"
    return None
