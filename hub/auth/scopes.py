"""Scopes and trust tiers (docs/50-security.md §3-4)."""

from __future__ import annotations

import re
from collections.abc import Iterable

ALL_SCOPES: frozenset[str] = frozenset(
    {
        "hub:read",
        "hub:send",
        "hub:rooms",
        "hub:tasks",
        "hub:goals",
        "hub:directives",
        "hub:teams",
        "hub:provision",
        "agents:spawn",
        "brain:read",
        "brain:read_content",
        "brain:admin",
        "admin",
        "auth:introspect",
    }
)

TIERS = ("owner", "local", "public", "external")

# Most a tier may ever hold. A scope outside this set cannot be granted to that tier.
# `hub:rooms` covers create/invite/remove, so public and external tiers never get it.
TIER_MAX_SCOPES: dict[str, frozenset[str]] = {
    "owner": ALL_SCOPES,
    "local": frozenset(
        {
            "hub:read",
            "hub:send",
            "hub:rooms",
            "hub:tasks",
            "hub:goals",
            "hub:directives",
            "hub:teams",
            "hub:provision",
            "agents:spawn",
            "brain:read",
            "brain:read_content",
            "auth:introspect",
        }
    ),
    "public": frozenset({"hub:read", "hub:send", "hub:tasks", "brain:read"}),
    "external": frozenset({"hub:read", "hub:send"}),
}

# Scopes that are never handed down: not to spawned sessions, not to child agents.
NEVER_DELEGATED: frozenset[str] = frozenset(
    {"admin", "brain:admin", "agents:spawn", "auth:introspect", "hub:teams", "hub:provision"}
)

SESSION_DEFAULT_SCOPES: tuple[str, ...] = (
    "hub:read",
    "hub:send",
    "hub:rooms",
    "hub:tasks",
    "brain:read",
    "brain:read_content",
)


class ScopeError(ValueError):
    pass


# Per-domain brain scopes: `brain:read:<domain>` / `brain:read_content:<domain>` where domain is
# `area` or `area/project` (the first two folder levels of a note, see brain/parser.py). Prefix
# based: a grant on `business` covers `business/myhomebase`.
DOMAIN_SCOPE = re.compile(
    r"^(brain:read|brain:read_content):([a-z0-9-]{1,64}(?:/[a-z0-9-]{1,64})?)$"
)


def split_domain_scope(scope: str) -> tuple[str, str] | None:
    """`brain:read:business/x` -> (`brain:read`, `business/x`); None if not a domain scope."""
    m = DOMAIN_SCOPE.match(scope)
    return (m.group(1), m.group(2)) if m else None


def normalize(scopes: Iterable[str]) -> list[str]:
    """Validate against the known scope list (plus per-domain brain scopes); sorted, unique."""
    out = set(scopes)
    unknown = {s for s in out if s not in ALL_SCOPES and split_domain_scope(s) is None}
    if unknown:
        raise ScopeError(f"unknown scopes: {sorted(unknown)}")
    return sorted(out)


def check_tier(tier: str, scopes: Iterable[str]) -> None:
    """Tier ceilings. Per-domain brain scopes are an explicit, narrowed grant, so every tier may
    hold them (this is how public/external identities get a slice of the brain)."""
    if tier not in TIER_MAX_SCOPES:
        raise ScopeError(f"unknown tier: {tier}")
    excess = {s for s in set(scopes) - TIER_MAX_SCOPES[tier] if split_domain_scope(s) is None}
    if excess:
        raise ScopeError(f"tier {tier} cannot hold scopes: {sorted(excess)}")


def covers(held: Iterable[str], scope: str) -> bool:
    """Does the set `held` grant `scope`? Exact match, or for a domain scope: the unscoped base
    scope (`brain:read` covers `brain:read:x`) or a grant on the same domain or an ancestor."""
    held = set(held)
    if scope in held:
        return True
    parsed = split_domain_scope(scope)
    if parsed is None:
        return False
    base, domain = parsed
    if base in held:
        return True
    for h in held:
        hp = split_domain_scope(h)
        if hp and hp[0] == base and (domain == hp[1] or domain.startswith(hp[1] + "/")):
            return True
    return False


def check_subset(child: Iterable[str], parent: Iterable[str]) -> None:
    """Child scopes must be covered by the parent's (a domain scope may narrow a parent's)."""
    parent = set(parent)
    excess = {c for c in set(child) if not covers(parent, c)}
    if excess:
        raise ScopeError(f"child scopes exceed parent's: {sorted(excess)}")
