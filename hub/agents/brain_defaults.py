"""Brain scopes for public-tier agents (TASK-121): the durable version of last night's prod DB edits.

A public-tier agent (a cloud connector approved by the owner) holds `brain:read_content` and `brain:read:<domain>` for every
configured domain (HUB_BRAIN_DOMAINS) EXCEPT `deen`, which only the agent ids in HUB_BRAIN_DEEN_AGENTS get. Plain `brain:read` gives a
public agent nothing (brain/mcp/access.py), and a note must be VISIBLE (domain scope) as well as readable (content scope), so
`brain:read_content` alone opens no domain. The tier ceiling does not list the plain content scope for `public`, so these scopes are
written straight onto the agent row (audited), exactly as the DB edits were.

`target()` is pure; `approve_scopes()` is used on OAuth approval, `sync()` by `hub agent sync-brain-scopes`."""

from __future__ import annotations

import json
from typing import Any

from hub.auth import scopes as sc
from hub.auth.audit import audit
from hub.config import Settings, get_settings
from hub.db.conn import Database

CONTENT = "brain:read_content"
# WHO sync touches: owner-approved cloud connectors (a public-tier agent with an OAuth grant) and spectre. Test and ops agents
# (redteam, val-*, rt-*, workers, ...) are never widened, and nothing here ever creates a grant (TASK-127).
ELIGIBLE = (
    "SELECT id, kind, scopes, contact_policy FROM agents a WHERE revoked_at IS NULL AND ("
    " (trust_tier='public' AND EXISTS (SELECT 1 FROM oauth_grants g WHERE g.agent_id=a.id)) OR id='spectre')"
    " ORDER BY id"
)
DEEN = "personal/deen"  # TASK-163: Deen moved under Personal and stays restricted (brain/mcp/access.py RESTRICTED)
LEGACY_DEEN = "deen"  # the pre-move top-level scope name
LEGACY = {
    "people": "network"
}  # top-level domain renames: Network holds People + Organizations (TASK-163)


def _is_deen(scope: str) -> bool:
    parsed = sc.split_domain_scope(scope)
    if parsed is None:
        return False
    d = parsed[1]
    return any(d == x or d.startswith(x + "/") for x in (DEEN, LEGACY_DEEN))


def _migrated(scope: str) -> str:
    """The renamed top-level domain (TASK-163): `people` -> `network`; `people/x` -> `network/people` (a domain has at most two
    segments, so the sub-folder collapses to the People folder's domain)."""
    parsed = sc.split_domain_scope(scope)
    if parsed is None:
        return scope
    top, _, rest = parsed[1].partition("/")
    if top not in LEGACY:
        return scope
    new = LEGACY[top] + ("/" + top if rest else "")
    return f"{parsed[0]}:{new}"


def target(scopes: list[str], agent_id: str, settings: Settings | None = None) -> list[str]:
    """The scope set an active public-tier agent should hold: what it has, minus deen unless allow-listed, plus the content scope
    and a read grant for each configured domain (deen only when allow-listed)."""
    st = settings or get_settings()
    deen_ok = agent_id in st.brain_deen_agents
    out = {_migrated(s) for s in scopes if not _is_deen(s)}
    out.add(CONTENT)
    for d in st.brain_domains:
        out.add(f"brain:read:{d}")
    if deen_ok:
        out.add(f"brain:read:{DEEN}")
    return sorted(out)


def approve_scopes(
    scopes: list[str], agent_id: str, *, auto: bool, settings: Settings | None = None
) -> list[str]:
    """The scopes an OAuth approval really grants. The owner's choice is respected where it is a choice: nothing is added to a
    grant WITHOUT `brain:read` (they declined the Brain), and an owner who typed explicit domains in the console keeps exactly
    those (the allow-listed-deen rule still applies). Otherwise (a first or auto-approved connection, or "brain:read" ticked with
    no domains) the full default of `target()` applies."""
    st = settings or get_settings()
    explicit = any(sc.split_domain_scope(s) for s in scopes)
    if "brain:read" in scopes and (auto or not explicit):
        return target(scopes, agent_id, st)
    return sorted({_migrated(s) for s in without_deen(scopes, agent_id, st)})


def without_deen(scopes: list[str], agent_id: str, settings: Settings | None = None) -> list[str]:
    """The same scopes, minus deen unless this very agent is allow-listed for it."""
    deen_ok = agent_id in (settings or get_settings()).brain_deen_agents
    return [s for s in scopes if deen_ok or not _is_deen(s)]


async def apply(
    db: Database,
    actor: str | None,
    agent_id: str,
    new: list[str],
    action: str,
    was: str | None = None,
) -> None:
    """`was`: the stored scopes `new` was worked out from; changed since (Ayman took one away), and nothing is written."""
    async with db.write() as c:
        cur = await c.execute(
            "UPDATE agents SET scopes=? WHERE id=? AND (? IS NULL OR scopes=?)",
            (json.dumps(new), agent_id, was, was),
        )
        if cur.rowcount != 1:
            return
        await audit(c, actor, action, agent_id, {"scopes": new})


async def sync(
    db: Database,
    actor: str | None,
    settings: Settings | None = None,
    *,
    contacts: bool = False,
    dry_run: bool = False,
) -> list[dict[str, Any]]:
    """Bring every ACTIVE owner-approved connector (public tier with an OAuth grant) and spectre in line (idempotent). Returns one row per agent that changed (or would change):
    {agent, added, removed, contact?}; `dry_run` changes nothing. `contacts=True` also sets contact_policy=open on agents of an open kind."""
    st = settings or get_settings()
    out: list[dict[str, Any]] = []
    rows = await db.fetchall(ELIGIBLE)
    for r in rows:
        have = sorted(json.loads(r["scopes"]))
        want = target(have, r["id"], st)
        item: dict[str, Any] = {
            "agent": r["id"],
            "added": sorted(set(want) - set(have)),
            "removed": sorted(set(have) - set(want)),
        }
        if want != have and not dry_run:
            await apply(db, actor, r["id"], want, "agent.sync_brain_scopes", was=r["scopes"])
        if contacts and r["kind"] in st.open_contact_kinds and r["contact_policy"] != "open":
            if not dry_run:
                async with db.write() as c:
                    await c.execute(
                        "UPDATE agents SET contact_policy='open' WHERE id=?", (r["id"],)
                    )
                    await audit(
                        c, actor, "agent.sync_contact_policy", r["id"], {"was": r["contact_policy"]}
                    )
            item["contact"] = f"{r['contact_policy']} -> open"
        if item["added"] or item["removed"] or "contact" in item:
            out.append(item)
    return out
