#!/usr/bin/env python3
"""Post the daily self-test summary to #ops as the local agent `selftest` (TASK-064).

Input: a results file with lines `<item> PASS|FAIL` written by scripts/selftest.sh. The message is built HERE from
fixed-shape tokens only (item names matching [a-z0-9-]{1,30}, PASS/FAIL), so no tool output, path or secret can reach
#ops. The token comes from HUB_TOKEN_SELFTEST (environment, never argv); the hub URL must be https or loopback http.
Refuses to post unless the token really is the `selftest` agent at tier local. Exit 0 = posted (or --dry-run), 1 = the
post failed, 2 = bad input/setup."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import re
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

AGENT = "selftest"
ROOM = "#ops"
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,29}$")
MAX_ITEMS = 12
SLEPT_LINE = (
    "ran-during-sleep NOTE"  # said at the end of the summary; neither an item nor a verdict
)
SAFE_TEXT = re.compile(r"^[A-Za-z0-9 :./()·-]{1,400}$")


COUNT_LINE = re.compile(
    r"^(STALE|RETIRED) ([0-9]{1,4})$"
)  # the dod-check's counts: never red, said in the line


UPDATED_LINE = re.compile(
    r"^UPDATED ([a-z0-9]{1,12})$"
)  # a version changed in the last day: said, never red


def parse_updated(text: str) -> list[str]:
    return [m.group(1) for ln in text.splitlines() if (m := UPDATED_LINE.match(ln))]


def parse_counts(text: str) -> dict[str, int]:
    return {
        m.group(1).lower(): int(m.group(2))
        for ln in text.splitlines()
        if (m := COUNT_LINE.match(ln))
    }


def parse_results(text: str) -> list[tuple[str, bool]]:
    out: list[tuple[str, bool]] = []
    for line in text.splitlines():
        parts = line.split()
        if not parts or line == SLEPT_LINE or COUNT_LINE.match(line) or UPDATED_LINE.match(line):
            continue
        if len(parts) != 2 or not NAME_RE.match(parts[0]) or parts[1] not in ("PASS", "FAIL"):
            raise ValueError("results lines must be '<item> PASS|FAIL'")
        out.append((parts[0], parts[1] == "PASS"))
    if not out or len(out) > MAX_ITEMS:
        raise ValueError(f"expected 1..{MAX_ITEMS} result lines")
    return out


def compose(
    items: list[tuple[str, bool]],
    when: datetime | None = None,
    slept: bool = False,
    counts: dict[str, int] | None = None,
    parked: frozenset[str] = frozenset(),
    updated: list[str] | None = None,
) -> str:
    when = when or datetime.now(UTC)
    # a parked line that is red says so and is not counted: nobody has to act on it (hub_state `parked:<line>`)
    counted = [(n, p) for n, p in items if p or n not in parked]
    ok = sum(p for _, p in counted)
    verdict = "PASS" if ok == len(counted) else "FAIL"
    body = " · ".join(
        f"{n} {'PASS' if p else 'PARKED' if n in parked else 'FAIL'}" for n, p in items
    )
    text = f"selftest {when:%Y-%m-%d %H:%M} UTC: {verdict} ({ok}/{len(counted)}) {body}"
    for k in ("stale", "retired"):  # FAIL means broken; stale/retired are listed, never red
        if counts and counts.get(k):
            text += f" · {k}: {counts[k]}"
    if updated:
        text += " · updated: " + " ".join(updated[:8])
    if slept:
        text += " · ran during sleep"
    if not SAFE_TEXT.match(text):  # belt and braces: the shape above cannot fail this
        raise ValueError("refusing to post unexpected text")
    return text


def parked_lines(data: Path | None = None, now: datetime | None = None) -> frozenset[str]:
    """The lines parked today, read from the hub's database without touching it; none when it cannot be read."""
    data = data or Path(
        os.environ.get("AGENT_INFRA_DATA")
        or Path.home() / "Library" / "Application Support" / "agent-infra"
    )
    today = (now or datetime.now(UTC)).date().isoformat()
    out = set()
    try:
        db = (data / "hub" / "hub.db").resolve().as_uri()
        with contextlib.closing(sqlite3.connect(f"{db}?mode=ro", uri=True, timeout=5)) as c:
            rows = c.execute(
                "SELECT key, value FROM hub_state WHERE key LIKE 'parked:%'"
            ).fetchall()
        for key, value in rows:
            until = json.loads(value).get("until")
            if not until or today < str(until):
                out.add(key.removeprefix("parked:"))
    except (OSError, sqlite3.Error, ValueError, AttributeError):
        return frozenset()
    return frozenset(out)


async def post(call: Any, text: str) -> None:
    me = await call("whoami", {})
    if me.get("id") != AGENT or me.get("tier") != "local":
        raise PermissionError(
            f"token is {me.get('id')!r}/{me.get('tier')!r}, must be {AGENT!r} at tier local"
        )
    await call("send", {"room": ROOM, "text": text})


async def post_live(url: str, token: str, text: str) -> None:  # pragma: no cover - needs a live hub
    import httpx2
    from mcp.client.session import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    http = httpx2.AsyncClient(headers={"authorization": f"Bearer {token}"}, timeout=30)
    async with http, streamable_http_client(url, http_client=http) as (rd, wr):
        async with ClientSession(rd, wr) as s:
            await s.initialize()

            async def call(name: str, args: dict[str, Any]) -> Any:
                res = await s.call_tool(name, args)
                body = res.content[0].text if res.content else ""
                if res.is_error:
                    raise RuntimeError(f"{name} failed")
                return json.loads(body)

            await post(call, text)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("results", type=Path)
    ap.add_argument(
        "--url",
        default=os.environ.get("HUB_URL", "http://127.0.0.1:8700").removesuffix("/mcp") + "/mcp",
    )
    ap.add_argument("--dry-run", action="store_true", help="print the message, post nothing")
    a = ap.parse_args(argv)
    try:
        results = a.results.read_text()
        text = compose(
            parse_results(results),
            slept=SLEPT_LINE in results.splitlines(),
            counts=parse_counts(results),
            updated=parse_updated(results),
            parked=parked_lines(),
        )
    except (OSError, ValueError) as e:
        print(f"selftest_post: {e}", file=sys.stderr)
        return 2
    if a.dry_run:
        print(text)
        return 0
    u = urlsplit(a.url)
    if not (
        u.scheme == "https"
        or (u.scheme == "http" and (u.hostname or "") in ("127.0.0.1", "localhost", "::1"))
    ):
        print(
            "selftest_post: --url must be https or http on a loopback host (the token is sent in a header)",
            file=sys.stderr,
        )
        return 2
    token = os.environ.get("HUB_TOKEN_SELFTEST", "")
    if not token:
        print("selftest_post: set HUB_TOKEN_SELFTEST", file=sys.stderr)
        return 2
    try:
        with contextlib.suppress(KeyboardInterrupt):
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            from selftest_task import wait_for_hub

            wait_for_hub(a.url)
            asyncio.run(post_live(a.url, token, text))
            print("selftest_post: posted to #ops")
            return 0
    except Exception as e:  # never the exception text: it could echo a header
        print(f"selftest_post: could not post ({type(e).__name__})", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
