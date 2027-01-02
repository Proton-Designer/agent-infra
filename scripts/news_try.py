#!/usr/bin/env python3
"""A try of the three news feeds on past days, in a database of its own: what each feed would have shown.

    uv run python scripts/news_try.py --days 3 --account "$HOME/.claude"      # Haiku chooses: three sessions a day
    uv run python scripts/news_try.py --feeds-only                            # no model: which sources answer, and with how much
    uv run python scripts/news_try.py --days 3 --by-hand /tmp/news            # writes each question there; put the answers beside it

Reads the public feeds as they are now, so a feed that keeps only its newest posts has less for the earlier days, points are
today's, and the makers' pages without dates (Anthropic, xAI, Cohere) are left out. Nothing is written to the hub."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hub.db import migrate  # noqa: E402
from hub.db.conn import Database  # noqa: E402
from hub.news import choose, feeds, service  # noqa: E402

NAMES = {"new": "ADVANCEMENTS", "talk": "HYPE", "quiet": "QUIET SIGNAL"}


class ByHand:
    """Haiku's place taken by whoever reads <dir>/<day>-<feed>.ask.json and writes <day>-<feed>.json."""

    def __init__(self, folder: Path, day: Callable[[], str]) -> None:
        self.folder, self.day = folder, day

    async def choose(self, asked: choose.Asked) -> list[dict[str, Any]]:
        name = f"{self.day()}-{asked.feed}"
        (self.folder / f"{name}.ask.txt").write_text(choose.SYSTEMS[asked.feed] + "\n\n" + choose.render(asked))  # fmt: skip
        answer = self.folder / f"{name}.json"
        if not answer.exists():
            raise SystemExit(f"answer {answer} (the question is beside it), then run this again")
        return json.loads(answer.read_text())


def of_the_past(s: feeds.Source, at: datetime) -> feeds.Source:
    """The two sources that only tell of now, asked for the days before `at`."""
    if s.name.startswith("Hacker News"):
        since, until = int((at - timedelta(days=3)).timestamp()), int(at.timestamp())
        points = "points%3E80" if s.kind == "talk" else "points%3E10"
        when = f"created_at_i%3E{since},created_at_i%3C{until},{points}"
        return replace(s, url=f"{feeds._HN}search_by_date?tags=story&query=AI&hitsPerPage=200&numericFilters={when}")  # noqa: SLF001  # fmt: skip
    if s.name == "Hugging Face papers":
        return replace(s, url=f"{s.url}&date={(at - timedelta(days=1)):%Y-%m-%d}")
    return s


async def run(args: argparse.Namespace) -> None:
    tz = ZoneInfo(args.tz)
    last = datetime.now(tz).date() - timedelta(days=args.skip)
    kept: dict[str, bytes] = {}

    async def get(url: str) -> bytes:
        if url not in kept:
            kept[url] = await service.fetch(url)
        return kept[url]

    async def idle() -> bool:
        return False

    db = await Database.open(str(Path(tempfile.mkdtemp(prefix="news-try-")) / "try.db"))
    await migrate.migrate(db)
    try:
        for back in range(args.days - 1, -1, -1):
            day = last - timedelta(days=back)
            at = datetime.combine(day, time(service.HOUR, 5), tz).astimezone(UTC)
            make: Callable[[str], choose.Chooser] = (
                (lambda _a, d=day: ByHand(args.by_hand, d.isoformat))
                if args.by_hand
                else (lambda a: choose.ClaudeChooser(args.claude, a))
            )
            sources = [of_the_past(s, at) for s in feeds.SOURCES if s.read is not feeds.linked]
            news = service.News(db, (args.account,), make, args.tz, sources=sources, get=get, busy=idle)  # fmt: skip
            answered = await news.collect(at)
            print(f"\n=== {day:%A %d %B} ({answered} of {len(sources)} sources answered)")
            if args.feeds_only:
                for r in await db.fetchall("SELECT source, kind, COUNT(*) AS n FROM news_items GROUP BY 1, 2 ORDER BY 2, 1"):  # fmt: skip
                    print(f"  {r['kind']:5} {r['source']}: {r['n']}")
                for feed, name in NAMES.items():
                    print(f"{name}: {len(await news.candidates(feed, at))} to choose from")
                return
            if not await news.choose(at, day.isoformat()):
                raise SystemExit("no answer: is that account signed in?")
            rows = await news.shown(day.isoformat())
            for feed, name in NAMES.items():
                mine = [x for x in rows if x.section == feed]
                print(f"\n{name} ({len(mine)})")
                for x in mine:
                    print(f"- {x.line}\n    {x.source}, {x.how}{', ' + x.claim if x.claim else ''}: {x.why}")  # fmt: skip
    finally:
        await db.close()


def main() -> None:
    p = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    p.add_argument("--days", type=int, default=3)
    p.add_argument("--skip", type=int, default=0, help="end this many days before today")
    p.add_argument("--tz", default="America/Chicago")
    p.add_argument("--claude", default="claude")
    p.add_argument("--account", default="")
    p.add_argument("--feeds-only", action="store_true")
    p.add_argument("--by-hand", type=Path)
    args = p.parse_args()
    if args.by_hand:
        args.by_hand.mkdir(parents=True, exist_ok=True)
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
