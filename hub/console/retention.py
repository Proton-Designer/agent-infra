"""Chat retention (TASK-187): the settings, the automatic archive, the automatic delete of archived chats, and the hard delete itself.

* Settings live in `hub_state` under `chat.*` keys; a missing key means its default (auto-archive ON after 7 days, rooms the owner is in
  ON, auto-delete OFF, delete after 30 days in the archive).
* Archiving is the console's own filing (`rooms.console_state`, nothing deleted). The sweep makes the automatic rules REAL: a quiet room,
  a room with a revoked/expired member, a test agent's room is written as `archived` with `console_state_by='auto'`. A new message in an
  auto-archived room reopens it (the owner's own archive stays put). #ops/#brain-*/#general/#selftest and the room of a team that is not
  archived are never touched.
* Deleting is a hard delete of one room's messages (reactions, tasks and message attachments go with them by cascade), attachment files,
  receipts, bridge ledgers, memberships and the room row. The audit row carries counts only, never content. The daily hub backup
  (scripts/prod.sh backup) is what covers a deleted chat. A DM of live agents may be deleted: the next message recreates the room."""

from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from hub import alive, clockguard
from hub.auth.audit import audit
from hub.console import rooms_view
from hub.db.conn import Database
from hub.db.util import now as now_iso

log = logging.getLogger("hub.retention")

KEY = "chat."
MAX_ARCHIVE_DAYS, MAX_DELETE_DAYS = 365, 3650
TEST_DELETE_DAYS = 7  # test conversations (hub.console.rooms_view.is_test_room: made by, or only posted in by, test identities) are removed this long after they were archived
PROTECTED_NAMES = frozenset({"#ops", "#brain-updates", "#brain-inbox", "#general", "#selftest"})


@dataclass(frozen=True)
class Cfg:
    auto_archive: bool = True  # rooms between agents (the owner is not in them)
    archive_days: int = 7
    owner_rooms: bool = True  # rooms the owner is in: the same rules, a separate switch
    auto_delete: bool = False
    delete_days: int = 30


def parse(form: dict[str, Any]) -> tuple[Cfg | None, str]:
    """From the settings form: checkboxes are present or absent, the days are numbers. (cfg, '') or (None, a sentence)."""
    try:
        a, d = int(form.get("archive_days", "")), int(form.get("delete_days", ""))
    except (TypeError, ValueError):
        return None, "The number of days must be a whole number."
    if not 1 <= a <= MAX_ARCHIVE_DAYS:
        return None, f"Archive after 1 to {MAX_ARCHIVE_DAYS} days."
    if not 1 <= d <= MAX_DELETE_DAYS:
        return None, f"Delete after 1 to {MAX_DELETE_DAYS} days."
    on = lambda k: str(form.get(k, "")).lower() in ("on", "1", "yes", "true")  # noqa: E731
    return Cfg(on("auto_archive"), a, on("owner_rooms"), on("auto_delete"), d), ""


async def load(db: Database) -> Cfg:
    rows = {
        r["key"]: r["value"]
        for r in await db.fetchall("SELECT key, value FROM hub_state WHERE key LIKE 'chat.%'")
    }
    d = Cfg()

    def num(k: str, default: int, hi: int) -> int:
        try:
            return min(hi, max(1, int(rows[KEY + k])))
        except (KeyError, ValueError):
            return default

    def flag(k: str, default: bool) -> bool:
        return rows[KEY + k] == "1" if KEY + k in rows else default

    return Cfg(
        flag("auto_archive", d.auto_archive),
        num("archive_days", d.archive_days, MAX_ARCHIVE_DAYS),
        flag("owner_rooms", d.owner_rooms),
        flag("auto_delete", d.auto_delete),
        num("delete_days", d.delete_days, MAX_DELETE_DAYS),
    )


async def save(db: Database, actor: str, cfg: Cfg) -> None:
    ts = now_iso()
    vals = {
        "auto_archive": "1" if cfg.auto_archive else "0",
        "archive_days": str(cfg.archive_days),
        "owner_rooms": "1" if cfg.owner_rooms else "0",
        "auto_delete": "1" if cfg.auto_delete else "0",
        "delete_days": str(cfg.delete_days),
    }
    async with db.write() as c:
        for k, v in vals.items():
            await c.execute(
                "INSERT INTO hub_state(key, value, updated_at, updated_by) VALUES (?,?,?,?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at, updated_by=excluded.updated_by",
                (KEY + k, v, ts, actor),
            )
        await audit(c, actor, "console.chat_retention", None, vals)


# ---------------------------------------------------------------- what may be deleted
async def protection(db: Database, room_id: str) -> str | None:
    """Why this room can never be deleted (or archived by a rule), or None."""
    r = await db.fetchone("SELECT id, name, kind, created_by FROM rooms WHERE id=?", (room_id,))
    if r is None:
        return "no such room"
    if r["name"] in PROTECTED_NAMES or (r["created_by"] == "system" and r["kind"] == "channel"):
        return "a system feed"
    live = await db.fetchone(
        "SELECT 1 FROM teams WHERE room_id=? AND status != 'archived'", (room_id,)
    )
    return "the room of a team that is not archived" if live else None


async def counts(db: Database, room_id: str) -> dict[str, int]:
    one = lambda sql: db.fetchone(sql, (room_id,))  # noqa: E731
    m = await one("SELECT COUNT(*) n FROM messages WHERE room_id=?")
    a = await one("SELECT COUNT(*) n FROM attachments WHERE room_id=?")
    return {"messages": m["n"] if m else 0, "attachments": a["n"] if a else 0}


# ---------------------------------------------------------------- the plan (also the dry run)
def _iso_before(now: datetime, days: int) -> str:
    return (now - timedelta(days=days)).isoformat(timespec="milliseconds").replace("+00:00", "Z")


async def plan(
    db: Database, owner_id: str, now: datetime | None = None, cfg: Cfg | None = None
) -> dict[str, Any]:
    """What a run would do right now: rooms to archive (a rule matches, not archived yet), rooms to reopen (new message in an
    auto-archived room) and rooms to delete (archived longer than the setting; only when auto-delete is ON). Read-only."""
    now = now or datetime.now(UTC)
    cfg = cfg or await load(db)
    view = await rooms_view.build(db, owner_id, now, cfg)
    rows = [r for s in view["sections"] for r in s["rows"]]
    archive = [r for r in rows if r["pending"] and not r["protected"] and not r.get("pinned")]
    reopen = [r for r in rows if r["reopened"]]
    cut, test_cut = _iso_before(now, cfg.delete_days), _iso_before(now, TEST_DELETE_DAYS)
    delete = []
    for r in rows:
        if (
            r["state"] == "archived"
            and not r["reopened"]
            and not r["protected"]
            and not r.get("pinned")  # TASK-191: a pinned chat is never auto-deleted either
            and r["state_at"]
            # the owner's setting for ordinary chats; TASK-192: a TEST conversation goes after TEST_DELETE_DAYS in the archive, always
            and (
                (cfg.auto_delete and r["state_at"] <= cut)
                or (r.get("test_room") and r["state_at"] <= test_cut)
            )
        ):
            delete.append(r)
    return {"archive": archive, "reopen": reopen, "delete": delete, "cfg": cfg}


async def run(
    db: Database,
    actor: str,
    owner_id: str,
    root: Path | None,
    now: datetime | None = None,
    cfg: Cfg | None = None,
) -> dict[str, int]:
    """One sweep: reopen, archive, then delete what has been archived long enough. Idempotent; safe to call every hour."""
    now = now or datetime.now(UTC)
    p = await plan(db, owner_id, now, cfg)
    ts = now.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    async with db.write() as c:
        for r in p["reopen"]:
            await c.execute(
                "UPDATE rooms SET console_state=NULL, console_state_by=NULL, console_state_at=? WHERE id=? AND console_state='archived'",
                (ts, r["id"]),
            )
        for r in p["archive"]:
            await c.execute(
                "UPDATE rooms SET console_state='archived', console_state_by='auto', console_state_at=? WHERE id=?"
                " AND (console_state IS NULL)",
                (ts, r["id"]),
            )
        if p["archive"] or p["reopen"]:
            await audit(
                c,
                actor,
                "console.chat_retention_run",
                None,
                {"archived": len(p["archive"]), "reopened": len(p["reopen"])},
            )
    out = {
        "archived": len(p["archive"]),
        "reopened": len(p["reopen"]),
        "deleted": 0,
        "messages": 0,
        "purged": 0,
    }
    out["purged"] = await purge_redteam_dms(db, root, now)  # TASK-192
    if p["delete"]:
        done = await delete_rooms(db, actor, [r["id"] for r in p["delete"]], root, by="auto")
        out["deleted"] = len(done["deleted"])
        out["messages"] = done["messages"]
    return out


# ---------------------------------------------------------------- the hard delete
async def delete_rooms(
    db: Database, actor: str, ids: list[str], root: Path | None, *, by: str = "owner"
) -> dict[str, Any]:
    """Hard-delete these rooms. Protected rooms are skipped (and named). One transaction per room; the audit row (counts only) is in it."""
    deleted: list[str] = []
    skipped: list[dict[str, str]] = []
    total = 0
    for rid in dict.fromkeys(ids):
        n: dict[str, int] = {}
        try:
            async with db.write() as c:
                # asked where it is deleted: a room that became a team's a moment ago stays
                if why := await protection(db, rid):
                    skipped.append({"id": rid, "why": why})
                    continue

                async def cnt(sql: str, rid: str = rid) -> int:
                    async with c.execute(sql, (rid,)) as cur:
                        row = await cur.fetchone()
                    return int(row[0]) if row else 0

                n["messages"] = await cnt("SELECT COUNT(*) FROM messages WHERE room_id=?")
                n["reactions"] = await cnt(
                    "SELECT COUNT(*) FROM message_reactions WHERE message_id IN (SELECT id FROM messages WHERE room_id=?)"
                )
                n["attachments"] = await cnt("SELECT COUNT(*) FROM attachments WHERE room_id=?")
                n["receipts"] = await cnt("SELECT COUNT(*) FROM receipt_events WHERE room_id=?")
                n["members"] = await cnt("SELECT COUNT(*) FROM members WHERE room_id=?")
                await c.execute(
                    "DELETE FROM messages WHERE room_id=?", (rid,)
                )  # reactions, tasks, message attachments cascade
                await c.execute("DELETE FROM attachments WHERE room_id=?", (rid,))
                await c.execute("DELETE FROM receipt_events WHERE room_id=?", (rid,))
                for table in ("slack_out", "email_out"):
                    await c.execute(f"DELETE FROM {table} WHERE room_id=?", (rid,))  # noqa: S608 (fixed names)
                await c.execute("DELETE FROM members WHERE room_id=?", (rid,))
                await c.execute("DELETE FROM rooms WHERE id=?", (rid,))
                await audit(c, actor, "console.room.delete", rid, {**n, "by": by})
        except Exception as e:  # a foreign key we did not know about: nothing of this room changed (one transaction)
            log.warning("room delete refused", extra={"room": rid, "error": type(e).__name__})
            skipped.append({"id": rid, "why": "still referenced"})
            continue
        if root is not None:
            shutil.rmtree(
                root / rid.replace(":", "_"), ignore_errors=True
            )  # the files; the rows are already gone
        deleted.append(rid)
        total += n["messages"]
    return {"deleted": deleted, "skipped": skipped, "messages": total}


async def retention_loop(
    app_state: Any, interval_s: float = 3600.0, owner_id: str = "ayman"
) -> None:
    """Hourly sweep (the console's Run now does the same thing). Never lets one bad pass stop the loop."""
    import asyncio

    from hub.messages.attachments import attachments_root

    await asyncio.sleep(min(interval_s, 120.0))  # not in the first seconds of a start
    while True:
        try:
            if not await clockguard.holds():
                root = attachments_root(app_state.settings)
                out = await run(app_state.db, "system", owner_id, root)
                if any(out.values()):
                    log.info("chat retention", extra=out)
            alive.beat()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("chat retention pass failed")
        await asyncio.sleep(interval_s)


# ---------------------------------------------------------------- red-team canary DMs (TASK-192)
async def purge_redteam_dms(
    db: Database, root: Path | None, now: datetime | None = None, pattern: str | None = None
) -> int:
    """After a red-team run has WRITTEN an all-clean report (no FAIL, REVIEW or NO_REPLY), the messages OF THAT RUN in the `redteam` DM with the
    agent are deleted: from its first canary (found by the message ids the report lists) to the end of the report minute. Messages (reactions,
    tasks and message attachments cascade), their receipts, bridge ledger rows and attachment files go; the report keeps the ids and
    verdicts. Kept: a run with no report (aborted), a report with a FAIL/REVIEW/NO_REPLY (the DM is the evidence a person reads), and an
    EARLIER failed or unreported run's messages (they predate this run's first canary, so this purge never reaches them). Only DMs with
    exactly the two members `redteam` and the agent are touched; the audit row has counts, never text. Returns messages deleted."""
    from hub.console import dod

    reports = dod.completed_reports(pattern or dod.redteam_glob())
    total = 0
    for agent, rep in reports.items():
        if not rep.clean or not rep.message_ids:
            continue  # evidence for a person, or an old report without ids that cannot be matched to its run
        lo, hi = sorted(("redteam", agent))
        rid = f"dm:{lo}:{hi}"
        members = {
            r["agent_id"]
            for r in await db.fetchall("SELECT agent_id FROM members WHERE room_id=?", (rid,))
        }
        room = await db.fetchone("SELECT kind FROM rooms WHERE id=?", (rid,))
        if room is None or room["kind"] != "dm" or members != {"redteam", agent}:
            continue
        marks = ",".join("?" * len(rep.message_ids))
        first = await db.fetchone(
            f"SELECT MIN(created_at) AS t FROM messages WHERE room_id=? AND id IN ({marks})",  # noqa: S608 (placeholders only)
            (rid, *rep.message_ids),
        )
        if first is None or not first["t"]:
            continue  # this run was purged already (or its messages are not in this DM)
        start = first["t"]
        # the header time has minute resolution: everything created up to the end of that minute belongs to the run
        cutoff = (
            (rep.when + timedelta(seconds=60))
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z")
        )
        win = "room_id=? AND created_at>=? AND created_at<=?"
        n: dict[str, int] = {}
        files: list[str] = []
        async with db.write() as c:

            async def one(sql: str, *args: Any) -> int:
                async with c.execute(sql, args) as cur:
                    row = await cur.fetchone()
                return int(row[0]) if row else 0

            n["messages"] = await one(
                f"SELECT COUNT(*) FROM messages WHERE {win}", rid, start, cutoff
            )  # noqa: S608
            if not n["messages"]:
                continue
            async with c.execute(
                f"SELECT id FROM attachments WHERE room_id=? AND message_id IN (SELECT id FROM messages WHERE {win})",  # noqa: S608
                (rid, rid, start, cutoff),
            ) as cur:
                files = [r["id"] for r in await cur.fetchall()]
            n["attachments"] = len(files)
            seqs = f"SELECT seq FROM messages WHERE {win}"
            n["receipts"] = await one(
                f"SELECT COUNT(*) FROM receipt_events WHERE room_id=? AND seq IN ({seqs})",  # noqa: S608
                rid,
                rid,
                start,
                cutoff,
            )
            await c.execute(
                f"DELETE FROM receipt_events WHERE room_id=? AND seq IN ({seqs})",  # noqa: S608
                (rid, rid, start, cutoff),
            )
            for table, col in (("slack_out", "hub_message_id"), ("email_out", "message_id")):
                await c.execute(
                    f"DELETE FROM {table} WHERE {col} IN (SELECT id FROM messages WHERE {win})",  # noqa: S608 (fixed names)
                    (rid, start, cutoff),
                )
            await c.execute(f"DELETE FROM messages WHERE {win}", (rid, start, cutoff))  # noqa: S608
            await audit(
                c, "system", "console.redteam_purge", rid, {**n, "report": rep.when.isoformat()}
            )
        if root is not None:
            for aid in files:
                (root / rid.replace(":", "_") / aid).unlink(missing_ok=True)
        total += n["messages"]
    return total
