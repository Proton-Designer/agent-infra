"""Who may see what: domain scoping (decided 2-level domains, prefix-based).

Rules:
- `brain:admin` sees everything.
- owner/local tier with plain `brain:read` see all domains.
- public/external (and anyone without plain `brain:read`) see only domains they hold explicitly
  as `brain:read:<domain-prefix>`; plain `brain:read` gives them nothing.
- `brain:read_content` is needed for read_note in every case, and the note must also be visible.
- A prefix `business` covers `business` and `business/anything`, never `businessx`.
- RESTRICTED domains (`personal/deen`, TASK-163): a prefix that merely covers one (`personal`) does NOT open it. Only an
  explicit grant at or below it (`brain:read:personal/deen`; the old `brain:read:deen` is accepted as an alias) does.
  `brain:admin` and owner/local plain `brain:read` (all_domains) still see everything.
The same rule exists twice on purpose: `domain_clause` (Cypher, applied in EVERY query) and
`domain_visible` (Python, used by fakes and tests).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

PRIVILEGED_TIERS = ("owner", "local")
# identical to the hub's DOMAIN_SCOPE vocabulary: no `:`/`_`/`.`, so a malformed scope can never
# form a `system:*` prefix
_PREFIX = re.compile(r"^[a-z0-9-]{1,64}(/[a-z0-9-]{1,64})?$")
# Deen lives under Personal but stays restricted: a `personal` grant never covers it.
RESTRICTED = ("personal/deen",)
# the pre-TASK-163 top-level domain names, accepted as aliases of their new path
ALIASES = {"deen": "personal/deen"}


def _under(d: str, p: str) -> bool:
    return d == p or d.startswith(p + "/")


def _alias(p: str) -> str:
    top, _, rest = p.partition("/")
    return ALIASES[top] + ("/" + rest if rest else "") if top in ALIASES else p


@dataclass(frozen=True)
class Access:
    agent_id: str
    tier: str
    all_domains: bool
    domains: tuple[str, ...]  # explicit prefixes (ignored when all_domains)
    content: bool  # holds the plain brain:read_content
    admin: bool
    content_domains: tuple[str, ...] = ()  # brain:read_content:<prefix> grants
    deny: tuple[
        str, ...
    ] = ()  # restricted domains this caller was NOT explicitly granted: beat any covering prefix

    @property
    def has_content(self) -> bool:
        """May use read_note at all (for some domain)."""
        return self.content or bool(self.content_domains)


def _prefixes(scopes: frozenset[str], base: str = "brain:read") -> tuple[str, ...]:
    out = []
    for s in scopes:
        if s.startswith(base + ":"):
            p = s[len(base) + 1 :].strip("/").casefold()
            if _PREFIX.match(p):
                out.append(_alias(p))
    return tuple(sorted(set(out)))


def from_introspection(data: dict[str, Any]) -> Access | None:
    """None when the token holds no brain read scope at all (caller answers 403)."""
    scopes = frozenset(data.get("scopes") or [])
    tier = str(data.get("tier") or "")
    admin = "brain:admin" in scopes
    domains = _prefixes(scopes)
    plain = "brain:read" in scopes
    all_domains = admin or (plain and tier in PRIVILEGED_TIERS)
    if not (all_domains or domains):
        return None
    # a restricted domain is denied unless an explicit grant sits at or below it (a covering prefix is not enough)
    deny = (
        ()
        if all_domains
        else tuple(r for r in RESTRICTED if not any(_under(p, r) for p in domains))
    )
    return Access(
        agent_id=str(data.get("agent_id") or ""),
        tier=tier,
        all_domains=all_domains,
        domains=domains,
        content="brain:read_content" in scopes,
        admin=admin,
        content_domains=_prefixes(scopes, "brain:read_content"),
        deny=deny,
    )


def content_allowed(access: Access, domain: str | None) -> bool:
    """read_note permission for a note in `domain`: the plain content scope, or a content grant
    whose prefix covers it. (Visibility of the note is checked separately and always required.)"""
    if access.content and not any(_under((domain or "").casefold(), r) for r in access.deny):
        return True
    d = (domain or "").casefold()
    if any(_under(d, r) for r in access.deny):
        return False
    return any(_under(d, p) for p in access.content_domains)


def domain_visible(access: Access, domain: str | None) -> bool:
    if access.all_domains:
        return True
    d = (domain or "").casefold()
    if any(_under(d, r) for r in access.deny):
        return False
    return any(_under(d, p) for p in access.domains)


def domain_clause(access: Access, alias: str) -> tuple[str, dict[str, Any]]:
    """(Cypher predicate, params) restricting `alias` (a :Note) to the caller's domains. The
    alias is a fixed identifier chosen by this package, never user input."""
    if access.all_domains:
        return "true", {}
    if not alias.isidentifier():
        raise ValueError("bad alias")
    clause = f"any(p IN $domains WHERE {alias}.domain = p OR {alias}.domain STARTS WITH p + '/')"
    params: dict[str, Any] = {"domains": list(access.domains)}
    if access.deny:  # a restricted domain is never opened by a covering prefix
        clause = (
            f"({clause} AND NOT any(dd IN $deny WHERE {alias}.domain = dd"
            f" OR {alias}.domain STARTS WITH dd + '/'))"
        )
        params["deny"] = list(access.deny)
    return clause, params
