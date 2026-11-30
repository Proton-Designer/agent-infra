"""Selftest task round trip (TASK-133): no worker needed. As the `selftest` agent, post a task to #selftest, claim it, a second
claim must lose (409), complete it, an illegal move afterwards must be refused (409), then read the room back and check the
states and the message envelope. Exit 0 = PASS, 1 = FAIL, 2 = setup error. Prints problems only (the caller discards output).

    HUB_TOKEN_ADMIN=<the selftest token> uv run python scripts/selftest_task.py [--url URL]

The token is read from the environment only. The finished task stays in the hidden #selftest room (TASK-186; created by migration 022, kept out of the Chat list; messages are never deleted); it is
terminal, so nothing can pick it up."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import secrets
import sys
import time
import urllib.request
from collections.abc import Awaitable, Callable
from typing import Any

Call = Callable[[str, dict[str, Any]], Awaitable[Any]]


HUB_WAIT_S = 90.0  # a deploy restarts the hub for about 20 s; a run that lands there waits instead of failing


def wait_for_hub(
    url: str,
    wait_s: float = HUB_WAIT_S,
    *,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> bool:
    """Wait until the hub answers /healthz (`url` is its /mcp). False after `wait_s`; the check then runs and fails as it would."""
    health = url.removesuffix("/mcp") + "/healthz"
    deadline = clock() + wait_s
    while True:
        try:
            with urllib.request.urlopen(health, timeout=5):  # noqa: S310 (main() allows only https or loopback)
                return True
        except OSError:
            if clock() >= deadline:
                return False
            sleep(2.0)


async def _refused(call: Call, name: str, args: dict[str, Any]) -> bool:
    try:
        await call(name, args)
    except RuntimeError:
        return True
    return False


async def run_check(call: Call, me: str) -> list[str]:
    """The problems found (empty = PASS)."""
    marker = "SELFTEST-" + secrets.token_hex(3).upper()
    bad: list[str] = []
    posted = await call(
        "post_task",
        {
            "room": "#selftest",
            "title": f"selftest task {marker}",
            "spec": "Nothing to do: the hub's own round-trip check.",
        },
    )
    tid = str(posted["id"])
    if posted.get("state") != "submitted":
        bad.append(f"a new task is {posted.get('state')!r}, not submitted")
    claimed = await call("claim_task", {"message_id": tid})
    if claimed.get("state") != "working" or claimed.get("assignee_id") != me:
        bad.append("claim did not make me the working assignee")
    if not await _refused(call, "claim_task", {"message_id": tid}):
        bad.append("a second claim of the same task was accepted")
    done = await call(
        "update_task", {"message_id": tid, "task_state": "completed", "note": "selftest"}
    )
    if done.get("state") != "completed":
        bad.append(f"complete returned {done.get('state')!r}")
    if not await _refused(call, "update_task", {"message_id": tid, "task_state": "working"}):
        bad.append("a completed task was moved back to working")
    hist = await call("get_history", {"room": "#selftest", "limit": 30})
    states: dict[str, str] = {}
    task_msg: dict[str, Any] | None = None
    for m in hist.get("messages", []):
        if m.get("id") == tid:
            task_msg = m
        data = m.get("data") or {}
        if m.get("kind") == "task_update" and (data.get("task") or m.get("thread_root")) == tid:
            state = str(m.get("content", "")).removeprefix("task ").split(":")[0]
            states[str(data.get("state") or state)] = str((m.get("from") or {}).get("id"))
    if task_msg is None:
        bad.append("the task is not in #selftest history")
    else:
        if task_msg.get("trust") != "untrusted_peer_content":
            bad.append("task envelope trust is not untrusted_peer_content")
        if (task_msg.get("from") or {}).get("id") != me or task_msg.get("kind") != "task":
            bad.append("task envelope sender/kind is wrong")
        if marker not in str(task_msg.get("content", "")):
            bad.append("task envelope lost its content")
    for st in ("working", "completed"):
        if states.get(st) != me:
            bad.append(f"no {st} task_update by me in the room history")
    return bad


async def main_async(url: str, token: str) -> int:
    import httpx2
    from mcp.client.session import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    http = httpx2.AsyncClient(
        headers={"authorization": f"Bearer {token}", "x-hub-comms-format": "full"}, timeout=70
    )
    async with http, streamable_http_client(url, http_client=http) as (rd, wr):
        async with ClientSession(rd, wr) as s:
            await s.initialize()

            async def call(name: str, args: dict[str, Any]) -> Any:
                res = await s.call_tool(name, args)
                text = getattr(res.content[0], "text", "") if res.content else ""
                if res.is_error:
                    raise RuntimeError(f"{name}: {text[:200]}")
                return json.loads(text)

            me = (await call("whoami", {}))["id"]
            bad = await run_check(call, me)
    print("PASS" if not bad else "FAIL: " + "; ".join(bad))
    return 0 if not bad else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument(
        "--url",
        default=os.environ.get("HUB_URL", "http://127.0.0.1:8700").removesuffix("/mcp") + "/mcp",
    )
    a = ap.parse_args(argv)
    from urllib.parse import urlsplit

    u = urlsplit(a.url)
    if not (
        u.scheme == "https"
        or (u.scheme == "http" and (u.hostname or "") in ("127.0.0.1", "localhost", "::1"))
    ):
        print("--url must be https or http on a loopback host", file=sys.stderr)
        return 2
    token = os.environ.get("HUB_TOKEN_ADMIN", "")
    if not token:
        print(
            "set HUB_TOKEN_ADMIN (the selftest token; never on the command line)", file=sys.stderr
        )
        return 2
    with contextlib.suppress(KeyboardInterrupt):
        wait_for_hub(a.url)
        return asyncio.run(main_async(a.url, token))
    return 2


if __name__ == "__main__":
    sys.exit(main())
