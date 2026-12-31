#!/usr/bin/env python3
"""Reads the real news feeds once and lets the real Haiku choose, in a throwaway database. Prints what Home would show.

PYTHONPATH=. uv run python scripts/news_try.py [--account ~/.claude-b] [--feeds-only]"""

from __future__ import annotations

import argparse
import asyncio
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hub.db import migrate
from hub.db.conn import Database
from hub.news.choose import ClaudeChooser
from hub.news.feeds import SOURCES
from hub.news.service import News

HOME = Path.home()


async def _no() -> bool:
    return False


async def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--account", default=str(HOME / ".claude-b"))
    p.add_argument("--binary", default=str(HOME / ".local/bin/claude"))
    p.add_argument("--feeds-only", action="store_true")
    a = p.parse_args()
    with tempfile.TemporaryDirectory() as folder:
        db = await Database.open(f"{folder}/try.db")
        await migrate.migrate(db)
        news = News(
            db, (a.account,), lambda x: ClaudeChooser(a.binary, x), "America/Chicago", busy=_no
        )
        now = datetime.now(UTC)
        print(f"{await news.collect(now)} of {len(SOURCES)} sources answered")
        for r in await db.fetchall("SELECT source, kind, COUNT(*) AS n, SUM(old) AS old FROM news_items GROUP BY 1, 2 ORDER BY 2, 1"):  # fmt: skip
            print(f"  {r['kind']:5} {r['source']}: {r['n']}{' (only noted)' if r['old'] else ''}")
        print(f"{len(await news.candidates(now))} to choose from")
        if not a.feeds_only and await news.choose(now, "today"):
            for x in await news.shown("today"):
                print(f"[{x.section}] {x.line}\n    {x.why} | {x.source}: {x.title} {x.link}")
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
