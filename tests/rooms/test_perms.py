"""Permission matrix (docs/20 section 5): table tests over the pure rules."""

import pytest

from hub.rooms import perms

# (room_kind, post_policy, role, tier) -> allowed?
POST = [
    ("channel", "all", "member", "local", True),
    ("channel", "all", None, "local", False),
    ("channel", "admins", "member", "local", False),
    ("channel", "admins", "admin", "local", True),
    ("channel", "admins", "owner", "local", True),
    ("channel", "admins", "member", "owner", True),  # ayman
    ("channel", "admins", "member", "public", False),
    ("dm", "all", "member", "local", True),
    ("group", "all", "member", "external", True),
    ("group", "all", None, "owner", False),
    ("dm", "all", None, "owner", True),  # TASK-223: Ayman may speak in two agents' DM
    ("dm", "all", None, "local", False),
]


@pytest.mark.parametrize("kind,policy,role,tier,ok", POST)
def test_post(kind, policy, role, tier, ok):
    assert (perms.can_post(kind, policy, role, tier) is None) is ok


INVITE = [
    ("group", "members", "member", "local", True),
    ("group", "members", None, "local", False),
    ("group", "admins", "member", "local", False),
    ("group", "admins", "admin", "local", True),
    ("group", "admins", "member", "owner", True),
    ("group", "members", "member", "public", False),
    ("dm", "admins", "owner", "owner", False),
    ("dm", "members", "member", "local", False),
]


@pytest.mark.parametrize("kind,policy,role,tier,ok", INVITE)
def test_invite(kind, policy, role, tier, ok):
    assert (perms.can_invite(kind, policy, role, tier) is None) is ok


# (room_kind, actor_role, actor_tier, target_role) -> allowed?
REMOVE = [
    ("group", "owner", "local", "member", True),
    ("group", "owner", "local", "admin", True),
    ("group", "admin", "local", "member", True),
    ("group", "admin", "local", "admin", False),
    ("group", "admin", "local", "owner", False),
    ("group", "owner", "local", "owner", False),  # owner can't be removed except by ayman
    ("group", "member", "local", "member", False),
    ("group", None, "local", "member", False),
    ("group", None, "owner", "owner", True),  # ayman can remove anyone
    ("group", "owner", "public", "member", False),
    ("group", "owner", "local", None, False),
    ("dm", "member", "owner", "member", False),
    ("group", "member", "local", None, False),  # unauthorized actor gets 403, not a 404 oracle
]


@pytest.mark.parametrize("kind,actor,tier,target,ok", REMOVE)
def test_remove(kind, actor, tier, target, ok):
    assert (perms.can_remove(kind, actor, tier, target) is None) is ok


# (room_kind, role, system_room, permanent) -> allowed?
LEAVE = [
    ("group", "member", False, False, True),
    ("group", "owner", False, True, True),
    ("channel", "member", True, False, True),  # session agents may leave system rooms
    ("channel", "member", True, True, False),  # permanent agents may not
    ("dm", "member", False, False, False),
    ("group", None, False, False, False),
]


@pytest.mark.parametrize("kind,role,sysroom,perm,ok", LEAVE)
def test_leave(kind, role, sysroom, perm, ok):
    assert (perms.can_leave(kind, role, sysroom, perm) is None) is ok


# (sender_tier, target_tier, policy, contacted) -> allowed?
DM = [
    ("local", "local", "open", False, True),
    ("local", "external", "contacts_only", False, False),  # random temp agent -> spectre
    ("local", "external", "contacts_only", True, True),
    ("owner", "external", "contacts_only", False, True),
    ("local", "local", "block_all", True, False),
    ("owner", "local", "block_all", False, True),
    ("public", "local", "open", False, True),
    ("public", "public", "open", False, False),
    ("public", "external", "open", False, False),
    ("external", "local", "open", False, False),  # external can't open DMs (docs/50 §3)
    ("external", "local", "open", True, False),
    ("owner", "external", "block_all", True, True),
    ("owner", "local", "open", False, True),
]


@pytest.mark.parametrize("st,tt,pol,contacted,ok", DM)
def test_dm(st, tt, pol, contacted, ok):
    assert (perms.can_dm(st, tt, pol, contacted) is None) is ok


def test_create_needs_scope():
    assert perms.can_create_room(frozenset(), "group") == (403, "missing scope hub:rooms")
    assert perms.can_create_room(frozenset({"hub:rooms"}), "group") is None
    assert perms.can_create_room(frozenset({"hub:rooms"}), "dm") is not None


def test_remove_denial_codes_do_not_leak_membership():
    assert perms.can_remove("group", "member", "local", None) == (
        403,
        "only owner/admin may remove members",
    )
    assert perms.can_remove("group", "owner", "local", None) == (404, "target is not a member")


# (inviter_tier, target_policy, shares_room) -> allowed?
ADD = [
    ("local", "open", False, True),
    ("local", "block_all", True, False),
    ("local", "contacts_only", False, False),
    ("local", "contacts_only", True, True),
    ("owner", "block_all", False, True),
    ("owner", "contacts_only", False, True),
    ("public", "contacts_only", False, False),
]


@pytest.mark.parametrize("tier,policy,shared,ok", ADD)
def test_add_member(tier, policy, shared, ok):
    assert (perms.can_add_member(tier, policy, shared) is None) is ok


def test_existing_dm_skips_only_the_external_cannot_open_rule():
    assert perms.can_dm("external", "local", "open", False, existing_dm=True) is None
    assert perms.can_dm("external", "local", "block_all", False, existing_dm=True) is not None
    assert perms.can_dm("local", "local", "block_all", True, existing_dm=True) is not None
    assert perms.can_dm("local", "external", "contacts_only", False, existing_dm=True) is not None
