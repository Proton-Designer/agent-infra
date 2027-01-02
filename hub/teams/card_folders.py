"""CARD FOLDERS (item 44), the hub's half: which cards should have a work folder, and what the host saw in it.

The hub sends orders in its answer to the host's member-state report (make / look / drop, by card id only); the host runs git
and reports back; the card shows the branch, the changed files and, for a folder that stayed, why. Off unless HUB_CARD_FOLDERS
names teams or single cards (to try it with one)."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from hub.auth.deps import AuthContext
from hub.db.conn import Database
from hub.rooms.errors import HubError
from hub.teams import blockers
from hub.teams import common as cm

KEY = "card_folder:"
AGAIN = timedelta(seconds=60)  # a folder is looked at, or tried for removal, this often
RETRY_MAKE = timedelta(minutes=10)  # one that could not be made
OVER = ("completed", "canceled", "failed")
FILES_MAX = 100
COMPARE = re.compile(r"^https://github\.com/[\w.-]+/[\w.-]+/compare/[0-9a-f]+\.\.\.[0-9a-f]+$")
NAMED: tuple[str, ...] = ()


def configure(named: str) -> None:
    global NAMED
    NAMED = tuple(x.strip() for x in named.split(",") if x.strip())


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


async def orders(
    db: Database, team_id: str, host: str, now: datetime | None = None
) -> dict[str, list[dict[str, str]]]:
    """{} when there is nothing to do. Folders that exist are still cleared away after the switch is turned off."""
    now = now or datetime.now(UTC)
    out: dict[str, list[dict[str, str]]] = {}
    rows = await db.fetchall(
        "SELECT t.message_id AS id, t.state, t.assignee_id, s.value AS kept FROM tasks t"
        " LEFT JOIN hub_state s ON s.key=? || t.message_id"
        " WHERE t.team_id=? AND (t.state='working' OR s.value IS NOT NULL)",
        (KEY, team_id),
    )
    for r in rows:
        kept = json.loads(r["kept"]) if r["kept"] else None
        if kept and kept.get("host") != host:
            continue
        failed = kept is not None and not kept.get("base") and not kept.get("gone")
        due = not kept or kept.get("at", "") <= _iso(now - (RETRY_MAKE if failed else AGAIN))
        wanted = team_id in NAMED or r["id"] in NAMED
        if (
            r["state"] == "working"
            and r["assignee_id"]
            and wanted
            and (not kept or failed or kept.get("gone"))
        ):
            if due:
                out.setdefault("make", []).append({"card": r["id"]})
        elif kept and not kept.get("gone") and kept.get("base") and due:
            if r["state"] in OVER:
                out.setdefault("drop", []).append({"card": r["id"]})
            else:
                out.setdefault("look", []).append({"card": r["id"], "base": kept["base"]})
    return out


def _clean(seen: dict[str, Any]) -> dict[str, Any]:
    """Only what is shown, and capped: it comes from outside."""
    out: dict[str, Any] = {
        k: str(seen[k])[:300]
        for k in ("path", "branch", "base", "tip", "kept", "error")
        if k in seen
    }
    if isinstance(seen.get("files"), list):
        out["files"] = [str(f)[:200] for f in seen["files"][:FILES_MAX]]
        out["more"] = seen["more"] if isinstance(seen.get("more"), int) else 0
    for k in ("commits", "unpushed"):
        if isinstance(seen.get(k), int):
            out[k] = seen[k]
    if "url" in seen:  # it becomes a link on the console: a GitHub comparison or nothing
        url = str(seen["url"])[:300]
        out["url"] = url if COMPARE.match(url) else ""
    if "gone" in seen:
        out["gone"] = seen["gone"] is True
    return out


async def report(
    db: Database,
    state: Any,
    ctx: AuthContext,
    team_ref: str,
    card: str,
    host: str,
    seen: dict[str, Any],
    now: datetime | None = None,
) -> dict[str, Any]:
    team = await cm.visible_team(db, ctx, team_ref)
    if not cm.sees_all(ctx):
        raise HubError(403, "only a director/host identity reports work folders")
    now = now or datetime.now(UTC)
    async with db.write() as c:  # the card is looked up and its folder noted in one step
        async with c.execute(
            "SELECT assignee_id FROM tasks WHERE message_id=? AND team_id=?", (card, team["id"])
        ) as cur:
            task = await cur.fetchone()
        if task is None:
            raise HubError(404, "task not found")
        async with c.execute("SELECT value FROM hub_state WHERE key=?", (KEY + card,)) as cur:
            row = await cur.fetchone()
        before = json.loads(row["value"]) if row else {}
        after = {**before, **_clean(seen), "host": str(host)[:80], "at": _iso(now)}
        if "error" not in seen:
            after.pop("error", None)
        await c.execute(
            "INSERT INTO hub_state(key, value, updated_at) VALUES (?,?,?) ON CONFLICT(key) DO UPDATE"
            " SET value=excluded.value, updated_at=excluded.updated_at",
            (KEY + card, json.dumps(after), _iso(now)),
        )
    new = (
        after.get("base")
        and not after.get("gone")
        and (not before.get("base") or before.get("gone"))
    )
    if new and task["assignee_id"]:
        from hub.teams import pipeline  # it imports this module for the card's view

        text = (
            f"Your work folder for card {card}: {after.get('path')} (branch {after.get('branch')}). Work on this card there. "
            "It is removed when the card is complete, unless something in it is unsaved or not pushed."
        )
        await pipeline._dm(  # noqa: SLF001
            db,
            state,
            blockers.HUB,
            task["assignee_id"],
            text,
            {"kind": "card_folder", "task_id": card},
        )
    return {"card": card}


async def of(db: Database, card: str) -> dict[str, Any] | None:
    """The card's folder as whoever reads the card sees it."""
    row = await db.fetchone("SELECT value FROM hub_state WHERE key=?", (KEY + card,))
    if not row:
        return None
    kept = json.loads(row["value"])
    return {k: v for k, v in kept.items() if k not in ("base", "host")}
