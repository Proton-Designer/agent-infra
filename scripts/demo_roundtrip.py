"""Phase 1 Done-when check over real HTTP: two agents, a group room, a DM, and
`wait_for_message` returning within a second of the other's `send`.

    HUB_TOKEN_A=... HUB_TOKEN_B=... uv run python scripts/demo_roundtrip.py [--url URL]

Tokens come from the environment only (never argv, so they stay out of `ps`). The URL defaults to
http://127.0.0.1:8700/mcp; for the MacBook over Tailscale Serve use https://<mini>.ts.net/hub/mcp.
Exit code 0 = PASS. Creates one room named demo-<random>; nothing else is changed.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import secrets
import sys
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx2
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

LIMIT_S = 1.0


@contextlib.asynccontextmanager
async def connect(url: str, token: str) -> AsyncIterator[ClientSession]:
    http = httpx2.AsyncClient(
        headers={"authorization": f"Bearer {token}", "x-hub-comms-format": "full"}, timeout=70
    )
    async with http, streamable_http_client(url, http_client=http) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            yield s


async def call(s: ClientSession, name: str, args: dict[str, Any]) -> Any:
    res = await s.call_tool(name, args)
    text = res.content[0].text if res.content else ""
    if res.is_error:
        raise SystemExit(f"FAIL: {name} -> {text}")
    return json.loads(text)


async def timed_wait(
    sender: ClientSession, waiter: ClientSession, send_args: dict[str, Any]
) -> tuple[float, dict[str, Any]]:
    """Start the waiter first, send after 0.5 s, return (seconds from send-returned to
    wait-returned, the received envelope)."""
    wait = asyncio.create_task(call(waiter, "wait_for_message", {"timeout_s": 20}))
    await asyncio.sleep(0.5)
    await call(sender, "send", send_args)
    sent_at = time.monotonic()
    got = await asyncio.wait_for(wait, 25)
    elapsed = time.monotonic() - sent_at
    if not got["messages"]:
        raise SystemExit("FAIL: wait_for_message returned no messages")
    return elapsed, got["messages"][0]


async def main(url: str) -> int:
    ta, tb = os.environ.get("HUB_TOKEN_A"), os.environ.get("HUB_TOKEN_B")
    if not ta or not tb:
        print("set HUB_TOKEN_A and HUB_TOKEN_B (two different agents' tokens)", file=sys.stderr)
        return 2
    async with connect(url, ta) as a, connect(url, tb) as b:
        me_a, me_b = await call(a, "whoami", {}), await call(b, "whoami", {})
        print(f"A = {me_a['id']} ({me_a['tier']})   B = {me_b['id']} ({me_b['tier']})")
        if me_a["id"] == me_b["id"]:
            print("FAIL: both tokens belong to the same agent", file=sys.stderr)
            return 1
        room = await call(
            a, "create_room", {"name": f"demo-{secrets.token_hex(3)}", "members": [me_b["id"]]}
        )
        print(f"A created room {room['name']} with B")
        t1, m1 = await timed_wait(a, b, {"room": room["id"], "text": "hello from A (room)"})
        t2, m2 = await timed_wait(b, a, {"to_agent": me_a["id"], "text": "hello from B (DM)"})
        ok = True
        for label, t, m, sender in (("room", t1, m1, me_a["id"]), ("DM", t2, m2, me_b["id"])):
            fast = t < LIMIT_S
            stamped = m["from"]["id"] == sender and m["trust"] == "untrusted_peer_content"
            print(
                f"{label}: delivered in {t * 1000:.0f} ms ({'ok' if fast else 'SLOW'}), "
                f"sender stamped by hub: {stamped}"
            )
            ok = ok and fast and stamped
        print("PASS" if ok else "FAIL")
        return 0 if ok else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--url",
        default=os.environ.get("HUB_URL", "http://127.0.0.1:8700") + "/mcp"
        if not os.environ.get("HUB_URL", "").endswith("/mcp")
        else os.environ["HUB_URL"],
    )
    sys.exit(asyncio.run(main(parser.parse_args().url)))
