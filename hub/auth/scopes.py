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
        "hub:owner_view",
    }
)

# WIDGET-ACCESS: reading what is Ayman's (what waits for him, his plans). Only by his own grant: in no default set, never delegated
OWNER_VIEW = "hub:owner_view"
BY_OWNER_ONLY = frozenset({OWNER_VIEW})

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
    "public": frozenset({"hub:read", "hub:send", "hub:tasks", "brain:read", OWNER_VIEW}),
    "external": frozenset({"hub:read", "hub:send"}),
}

# Scopes that are never handed down: not to spawned sessions, not to child agents.
NEVER_DELEGATED: frozenset[str] = (
    frozenset(
        {"admin", "brain:admin", "agents:spawn", "auth:introspect", "hub:teams", "hub:provision"}
    )
    | BY_OWNER_ONLY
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


# Restricted Brain domains (TASK-163): a grant on an ANCESTOR (`personal`) never covers them; only a grant at or below the
# restricted domain does. The same rule lives in brain/mcp/access.py (RESTRICTED): the two services keep their own copy on purpose.
RESTRICTED_DOMAINS = ("personal/deen",)
DOMAIN_ALIASES = {"deen": "personal/deen"}  # the pre-TASK-163 top-level name


def _canon(domain: str) -> str:
    top, _, rest = domain.partition("/")
    return DOMAIN_ALIASES[top] + ("/" + rest if rest else "") if top in DOMAIN_ALIASES else domain


def covers(held: Iterable[str], scope: str) -> bool:
    """Does the set `held` grant `scope`? Exact match, or for a domain scope: the unscoped base
    scope (`brain:read` covers `brain:read:x`) or a grant on the same domain or an ancestor. An ancestor grant does not
    cover a restricted domain (`brain:read:personal` does not cover `brain:read:personal/deen`)."""
    held = set(held)
    if scope in held:
        return True
    parsed = split_domain_scope(scope)
    if parsed is None:
        return False
    base, domain = parsed
    if base in held:
        return True
    domain = _canon(domain)
    restricted = next(
        (r for r in RESTRICTED_DOMAINS if domain == r or domain.startswith(r + "/")), None
    )
    for h in held:
        hp = split_domain_scope(h)
        if not (hp and hp[0] == base):
            continue
        hd = _canon(hp[1])
        if not (domain == hd or domain.startswith(hd + "/")):
            continue
        if restricted and not (hd == restricted or hd.startswith(restricted + "/")):
            continue  # an ancestor grant (e.g. `personal`) does not open a restricted domain
        return True
    return False


def check_subset(child: Iterable[str], parent: Iterable[str]) -> None:
    """Child scopes must be covered by the parent's (a domain scope may narrow a parent's)."""
    parent = set(parent)
    excess = {c for c in set(child) if not covers(parent, c)}
    if excess:
        raise ScopeError(f"child scopes exceed parent's: {sorted(excess)}")
