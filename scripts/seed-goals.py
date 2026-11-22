"""Seed the Control Center goals (TASK-053). Idempotent by title; creates nothing that already exists.

    HUB_TOKEN_ADMIN=... uv run python scripts/seed-goals.py [--url http://127.0.0.1:8700] [--dry-run]

The token (owner or local tier, scope hub:goals) comes from the environment, never argv, and is never printed. An owner
token issued before hub:goals existed lacks the scope: `scripts/prod.sh hub agent grant ayman hub:goals` first.
`--dry-run` prints the plan and calls nothing (it needs no token). Goals are one-line pointers, never note text.
Exit 0 = ok, 2 = setup/permission error.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Awaitable, Callable
from typing import Any

GOALS: list[dict[str, str]] = [
    {
        "title": "Agent Hub v1 (phases 1-5 + Definition of done)",
        "why": "One hub every agent (Claude Code, Spectre, ChatGPT, workers) talks through, built phase by phase until docs/60-build-plan.md's Definition of done holds.",
    },
    {
        "title": "Control Center (CC-1..CC-6)",
        "why": "A console on the Mini to see goals, agents, channels, the brain and security at a glance and act on them (docs/70-control-center.md).",
    },
    {
        "title": "Spectre over Slack",
        "why": "Spectre reachable through Slack with instant rings, addressing hub agents, and a kill switch, without trusting message content.",
    },
    {
        "title": "Remote access from MacBook/phone",
        "why": "Reach the hub and brain from the MacBook and phone over Tailscale, with a one-command outside test proving it.",
    },
]
OWNER = "ayman"

Call = Callable[[str, str, dict[str, Any] | None], Awaitable[tuple[int, Any]]]


NO_SCOPE = "403: the token lacks hub:goals (or is not owner/local). Run: scripts/prod.sh hub agent grant ayman hub:goals"


class SeedError(Exception):
    pass


async def plan(call: Call) -> list[dict[str, str]]:
    """The goals still missing (matched by title, case-insensitive, over every status)."""
    status, data = await call("GET", "/v1/goals", None)
    if status == 403:
        raise SeedError(NO_SCOPE)
    if status != 200:
        raise SeedError(f"listing goals failed: HTTP {status}")
    have = {str(g.get("title", "")).strip().casefold() for g in data.get("goals", [])}
    return [g for g in GOALS if g["title"].casefold() not in have]


async def seed(call: Call, *, dry_run: bool = False) -> tuple[list[str], list[str]]:
    todo = await plan(call)
    created: list[str] = []
    for g in todo:
        if dry_run:
            continue
        status, _ = await call("POST", "/v1/goals", {**g, "owner_id": OWNER})
        if status == 403:
            raise SeedError(NO_SCOPE)
        if status != 201:
            raise SeedError(f"creating {g['title']!r} failed: HTTP {status}")
        created.append(g["title"])
    skipped = [g["title"] for g in GOALS if g not in todo]
    return ([g["title"] for g in todo] if dry_run else created), skipped


def http_call(base: str, token: str) -> Call:  # pragma: no cover - network
    def one(method: str, path: str, body: dict[str, Any] | None) -> tuple[int, Any]:
        req = urllib.request.Request(
            base.rstrip("/") + path,
            method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as r:  # noqa: S310 - checked base below
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, {}

    async def call(method: str, path: str, body: dict[str, Any] | None) -> tuple[int, Any]:
        return await asyncio.to_thread(one, method, path, body)

    return call


def check_url(url: str) -> str:
    u = urllib.parse.urlparse(url)
    if u.scheme == "https" or (u.scheme == "http" and u.hostname in {"127.0.0.1", "localhost"}):
        return url
    raise SeedError("--url must be https or loopback http")


def main(argv: list[str] | None = None, call: Call | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    ap.add_argument("--url", default="http://127.0.0.1:8700")
    ap.add_argument("--dry-run", action="store_true", help="print the plan, change nothing")
    a = ap.parse_args(argv)
    try:
        if a.dry_run and call is None:
            print("plan (dry run, nothing sent): would create any of these that do not exist yet:")
            for g in GOALS:
                print(f"  - {g['title']}: {g['why']}")
            return 0
        if call is None:
            token = os.environ.get("HUB_TOKEN_ADMIN", "")
            if not token:
                raise SeedError("set HUB_TOKEN_ADMIN (owner or local token with hub:goals)")
            call = http_call(check_url(a.url), token)
        made, skipped = asyncio.run(seed(call, dry_run=a.dry_run))
    except SeedError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    verb = "would create" if a.dry_run else "created"
    for t in made:
        print(f"{verb}: {t}")
    for t in skipped:
        print(f"exists:  {t}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
