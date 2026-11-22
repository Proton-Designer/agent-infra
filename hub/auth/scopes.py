"""Scopes and trust tiers (docs/50-security.md §3-4)."""

from __future__ import annotations

from collections.abc import Iterable

ALL_SCOPES: frozenset[str] = frozenset(
    {
        "hub:read",
        "hub:send",
        "hub:rooms",
        "hub:tasks",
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
    {"admin", "brain:admin", "agents:spawn", "auth:introspect"}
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


def normalize(scopes: Iterable[str]) -> list[str]:
    """Validate against the known scope list; return sorted, de-duplicated."""
    out = set(scopes)
    unknown = out - ALL_SCOPES
    if unknown:
        raise ScopeError(f"unknown scopes: {sorted(unknown)}")
    return sorted(out)


def check_tier(tier: str, scopes: Iterable[str]) -> None:
    if tier not in TIER_MAX_SCOPES:
        raise ScopeError(f"unknown tier: {tier}")
    excess = set(scopes) - TIER_MAX_SCOPES[tier]
    if excess:
        raise ScopeError(f"tier {tier} cannot hold scopes: {sorted(excess)}")


def check_subset(child: Iterable[str], parent: Iterable[str]) -> None:
    """Child scopes must be a subset of the parent's."""
    excess = set(child) - set(parent)
    if excess:
        raise ScopeError(f"child scopes exceed parent's: {sorted(excess)}")
