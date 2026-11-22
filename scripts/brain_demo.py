"""Phase 2 Done-when helper: call brain-mcp tools over real HTTP.

    BRAIN_TOKEN=... uv run python scripts/brain_demo.py search "myhomebase"
    BRAIN_TOKEN=... uv run python scripts/brain_demo.py watch "<query>" [--timeout 90]
    BRAIN_TOKEN=... uv run python scripts/brain_demo.py neighbors "<title or drive_id>"
    BRAIN_TOKEN=... uv run python scripts/brain_demo.py get "<title or drive_id>"
    BRAIN_TOKEN=... uv run python scripts/brain_demo.py read <drive_id>
    BRAIN_TOKEN=... uv run python scripts/brain_demo.py stats

The token comes from the environment only (never argv: it would show in `ps`). The URL defaults to
http://127.0.0.1:8710/mcp (override with --url, e.g. https://<mini>.ts.net/brain/mcp).
`watch` polls search_notes until the query matches something new (the edit-a-note-in-Drive check:
it should appear within about a minute) and prints how long that took.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import sys
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx2
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client


@contextlib.asynccontextmanager
async def connect(url: str, token: str) -> AsyncIterator[ClientSession]:
    http = httpx2.AsyncClient(headers={"authorization": f"Bearer {token}"}, timeout=30)
    async with http, streamable_http_client(url, http_client=http) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            yield s


async def call(s: ClientSession, name: str, args: dict[str, Any]) -> Any:
    res = await s.call_tool(name, args)
    text = res.content[0].text if res.content else ""
    if res.is_error:
        raise SystemExit(f"{name}: {text}")
    try:
        return json.loads(text)
    except ValueError:
        return text


def show(rows: list[dict[str, Any]]) -> None:
    for r in rows:
        print(f"{r.get('drive_id', '?'):<36} {r.get('domain', ''):<22} {r.get('title', '')}")


async def run(args: argparse.Namespace) -> int:
    token = os.environ.get("BRAIN_TOKEN", "")
    if not token:
        print("set BRAIN_TOKEN in the environment", file=sys.stderr)
        return 2
    async with connect(args.url, token) as s:
        if args.cmd == "search":
            show((await call(s, "search_notes", {"query": args.arg, "k": 10}))["results"])
        elif args.cmd == "watch":
            start = time.monotonic()
            seen = {
                r["drive_id"]: r.get("modified_time")
                for r in (await call(s, "search_notes", {"query": args.arg}))["results"]
            }
            print(f"watching {args.arg!r} ({len(seen)} match now); edit a note in Drive...")
            while time.monotonic() - start < args.timeout:
                await asyncio.sleep(5)
                now = (await call(s, "search_notes", {"query": args.arg}))["results"]
                changed = [r for r in now if seen.get(r["drive_id"], "-") != r.get("modified_time")]
                if changed:
                    print(f"PASS: change visible after {time.monotonic() - start:.0f}s")
                    show(changed)
                    return 0
            print(f"FAIL: no change visible within {args.timeout}s")
            return 1
        elif args.cmd in ("neighbors", "get"):
            key = (
                {"drive_id": args.arg}
                if " " not in args.arg and len(args.arg) > 20
                else {"title": args.arg}
            )
            note = await call(s, "get_note", key)
            ptr = note["note"]
            if args.cmd == "get":
                print(json.dumps(note, indent=2)[:4000])
            else:
                nb = await call(s, "neighbors", {"drive_id": ptr["drive_id"], "depth": 1})
                print(f"{ptr['title']} ({ptr['domain']})")
                for n in nb["nodes"]:
                    print(f"  - {n.get('kind', '?'):<5} {n.get('title')}")
        elif args.cmd == "read":
            print((await call(s, "read_note", {"drive_id": args.arg}))["content"][:4000])
        elif args.cmd == "stats":
            print(json.dumps((await call(s, "graph_stats", {}))["stats"], indent=2))
    return 0


def main() -> None:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("cmd", choices=["search", "watch", "neighbors", "get", "read", "stats"])
    p.add_argument("arg", nargs="?", default="")
    p.add_argument("--url", default="http://127.0.0.1:8710/mcp")
    p.add_argument("--timeout", type=int, default=90)
    args = p.parse_args()
    if args.cmd != "stats" and not args.arg:
        p.error(f"{args.cmd} needs an argument")
    try:
        raise SystemExit(asyncio.run(run(args)))
    except (ExceptionGroup, OSError) as e:  # 401 / connection refused arrive as a task-group error
        print(
            f"could not talk to {args.url}: {type(e).__name__} (wrong BRAIN_TOKEN, or brain-mcp down?)",
            file=sys.stderr,
        )
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
