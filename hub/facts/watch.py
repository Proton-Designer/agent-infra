"""The hub reads Ayman's own new messages for the few statements it can recognise by itself: a venture or project is live,
paused or ended (hub/facts/words.py, no model). Nobody else's message is ever read here, and each of his is read alone.

The cursor (hub_state `facts_cursor`) moves in the same transaction as what was saved, so a restart neither misses a message
nor reads one twice. The first run starts at the newest message, and so does the first one after a time switched off: old chat
is never read. In shadow nothing is saved, only the number of each result.

Each sweep first applies what time has changed: a trip that ended, a change that begins today. Reads only read, so an answer can be
one sweep (20 s) behind."""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import aiosqlite

from hub import alive
from hub.db.conn import Database
from hub.facts import card, service, words
from hub.facts.rules import Category, Kind, Source

log = logging.getLogger("hub.facts")
CURSOR_KEY = "facts_cursor"
BATCH = 200


async def sweep(db: Database, now: datetime, cfg: service.Config | None = None) -> Counter[str]:
    """Reads what is new and returns how many statements had which result."""
    cfg = cfg or service.Config()
    mode, done = await service.mode(db, cfg), Counter[str]()
    kept = await db.fetchone("SELECT value FROM hub_state WHERE key=?", (CURSOR_KEY,))
    if mode == "off":
        if kept:
            async with db.write() as c:
                await c.execute("DELETE FROM hub_state WHERE key=?", (CURSOR_KEY,))
        return done
    if mode == "on":
        try:
            await service.settle(db, now, cfg.tz)
        except Exception:  # what he says is still read
            log.exception("facts: what time has changed could not be applied")
    newest = await db.fetchone("SELECT COALESCE(MAX(seq), 0) AS seq FROM messages")
    assert newest is not None
    if kept is None:
        async with db.write() as c:
            await service.put_state(c, CURSOR_KEY, str(newest["seq"]), now)
        return done
    if newest["seq"] <= int(kept["value"]):
        return done
    async with db.write() as c:
        # his words are read once: only from where the cursor still stands
        async with c.execute("SELECT value FROM hub_state WHERE key=?", (CURSOR_KEY,)) as cur:
            stands = await cur.fetchone()
        if stands is None or stands["value"] != kept["value"]:
            return done
        async with c.execute(
            "SELECT m.seq, m.id, m.body, m.created_at FROM messages m JOIN agents a ON a.id=m.sender_id"
            " WHERE m.seq > ? AND m.sender_id=? AND a.kind='human' AND m.kind IN ('text','task')"
            " ORDER BY m.seq LIMIT ?",
            (int(kept["value"]), service.OWNER, BATCH),
        ) as cur:
            rows = list(await cur.fetchall())
        async with c.execute(
            "SELECT a.label, a.subject_id FROM fact_aliases a JOIN fact_subjects s ON s.id=a.subject_id"
            " WHERE s.kind IN ('venture','project')"
        ) as cur:
            aliases = {r["label"]: r["subject_id"] for r in await cur.fetchall()}
        async with service.attempt(c, keep=mode == "on"):
            for m in rows:
                try:
                    async with service.attempt(c):
                        done.update(await _read(c, m, aliases, now, cfg))
                except Exception:  # one message that cannot be read must not stop the ones after it
                    log.exception("facts: message %s could not be read", m["id"])
                    done["failed"] += 1
            if done:
                await card.refresh(c, now, ZoneInfo(cfg.tz))
        if mode == "shadow":
            await service.count_shadow(c, list(done.elements()), now)
        # a full batch: there may be more of his below the newest message
        upto = rows[-1]["seq"] if len(rows) == BATCH else newest["seq"]
        await service.put_state(c, CURSOR_KEY, str(upto), now)
    return done


async def _read(
    c: aiosqlite.Connection,
    m: aiosqlite.Row,
    aliases: dict[str, str],
    now: datetime,
    cfg: service.Config,
) -> list[str]:
    said = {sid: (status, quote) for sid, status, quote in words.statuses(m["body"], aliases)}
    if not said or await cfg.is_outside(c, m["id"]):
        return []
    await service.activate(c, now)
    out: list[str] = []
    for sid, (status, quote) in said.items():
        if service.unfit(words.flat(m["body"])) or len(quote) > service.MAX_QUOTE:
            out.append("refused")
            continue
        if await service.forgotten(c, quote):  # written before he said forget, or in passing since
            out.append("ignored")
            continue
        draft = service.Draft(
            sid, "status", status, Category.VENTURE, Kind.DECLARED, Source.OWNER, quote, service.OWNER, m["id"],
            datetime.fromisoformat(m["created_at"]),
        )  # fmt: skip
        out.append((await service.save(c, draft, now)).result)
    return out


async def loop(db: Database, cfg: service.Config, every_s: float = 20.0) -> None:
    while True:  # at once first: a trip can have ended while the hub was off
        try:
            await sweep(db, datetime.now(UTC), cfg)
            alive.beat()
        except Exception:
            log.exception("facts sweep failed")
        await asyncio.sleep(every_s)
