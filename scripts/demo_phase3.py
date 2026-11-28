"""Phase 3 demo (TASK-040): post a task addressed to mini-worker (TASK-190: not the archived #work-queue) and watch it take it.

    HUB_TOKEN_ADMIN=... uv run python scripts/demo_phase3.py [--url URL] [--worker mini-worker] [--timeout-s 300]
    (or scripts/demo-phase3.sh, which finds the token for you)

Timeline printed: posted -> claimed (task_update working) -> busy (presence, id only) -> completed (task_update)
-> result DM received. PASS = claimed AND completed AND the worker's DM contains this run's random marker (proof
the agent really ran and answered); busy is reported but only REQUIRED with --strict (sub-second states can fall
between polls). Exit 0 = PASS, 1 = FAIL, 2 = setup error. Spends ONE agent run of the worker's credit.
The task is harmless: "reply with this made-up word". The token is read from the environment only."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import secrets
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

Call = Callable[[str, dict[str, Any]], Awaitable[Any]]
TERMINAL = ("completed", "failed", "canceled")


@dataclass
class Demo:
    marker: str
    task_id: str = ""
    timeline: list[tuple[float, str]] = field(default_factory=list)
    states: dict[str, float] = field(default_factory=dict)
    busy_at: float | None = None
    result_at: float | None = None
    result_ok: bool = False
    problems: list[str] = field(default_factory=list)

    def mark(self, t: float, what: str) -> None:
        self.timeline.append((t, what))

    @property
    def verdict(self) -> str:
        return "PASS" if not self.problems else "FAIL"


async def run_demo(
    call: Call,
    worker: str = "mini-worker",
    timeout_s: float = 300.0,
    *,
    poll_s: float = 1.5,
    strict: bool = False,
    settle_s: float = 15.0,
    me: str | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> Demo:
    d = Demo(marker="PHASE3-" + secrets.token_hex(3).upper())
    if me is None:
        me = str((await call("whoami", {})).get("id", ""))
    room = "dm:" + ":".join(
        sorted((me, worker))
    )  # where a task addressed to the worker (and its updates) live
    t0 = clock()
    posted = await call(
        "post_task",
        {
            "to_agent": worker,  # TASK-190: #work-queue is archived; a task goes to the worker directly (its DM with the poster)
            "title": f"phase 3 demo {d.marker}",
            "spec": f"Reply with exactly the single word {d.marker} and nothing else. Do not use any tools.",
        },
    )
    d.task_id = str(posted["id"])
    d.mark(0.0, f"task posted to {worker}")
    deadline, settled = t0 + timeout_s, None
    while clock() < deadline:
        now = clock() - t0
        hist = await call("get_history", {"room": room, "limit": 30})
        for m in hist.get("messages", []):
            data = m.get("data") or {}
            if (
                m.get("kind") == "task_update"
                and (data.get("task") or m.get("thread_root")) == d.task_id
            ):
                said = str(m.get("content", "")).removeprefix("task ").split(":")[0]
                st = str(data.get("state") or said)
                if st not in d.states:
                    d.states[st] = now
                    d.mark(now, f"task {st} (by {m['from']['id']})")
        if d.busy_at is None:
            agents = await call("list_agents", {})
            for a in agents.get("agents", []):
                if (
                    a.get("id") == worker
                    and a.get("status") == "busy"
                    and a.get("task") == f"task {d.task_id}"
                ):
                    d.busy_at = now
                    d.mark(now, f"{worker} presence busy (task id only)")
        # the hub rate-limits tool calls per minute: read the inbox only once the task has ended
        if d.result_at is None and any(x in d.states for x in TERMINAL):
            # only the DM with the worker: an unread backlog elsewhere (kept unread on purpose) would hide it
            args: dict[str, Any] = {"limit": 20, "mark_read": False}
            if me:
                args["room"] = "dm:" + ":".join(sorted((me, worker)))
            inbox = await call("read_inbox", args)
            for m in inbox.get("messages", []):
                if (
                    m["from"]["id"] == worker
                    and m.get("kind", "text") == "text"
                    and d.marker in str(m.get("content", ""))
                ):
                    d.result_at, d.result_ok = now, True
                    d.mark(now, "result DM received containing the marker")
        done = [s for s in TERMINAL if s in d.states]
        if done and (d.result_at is not None or "completed" not in d.states):
            break
        if done and settled is None:
            settled = (
                clock() + settle_s
            )  # the DM is sent just before the state change: give it a moment
        if settled is not None and clock() > settled:
            break
        await sleep(poll_s)
    if "working" not in d.states and "completed" not in d.states:
        d.problems.append("the worker never claimed the task (is it running?)")
    if "completed" not in d.states:
        failed = d.states.keys() & {"failed", "canceled"}
        d.problems.append(
            f"the task ended {sorted(failed)[0]}" if failed else "the task did not complete in time"
        )
    elif not d.result_ok:
        d.problems.append(
            "completed, but no result DM with this run's marker (the agent did not answer it)"
        )
    if strict and d.busy_at is None:
        d.problems.append("busy presence was never observed (--strict)")
    return d


def render(d: Demo) -> str:
    out = [f"task {d.task_id}  marker {d.marker}", ""]
    out += [f"  +{t:6.1f}s  {w}" for t, w in sorted(d.timeline)]
    if d.busy_at is None:
        out.append("  (busy presence not caught between polls: not an error unless --strict)")
    out += ["", d.verdict + ("" if not d.problems else ": " + "; ".join(d.problems))]
    return "\n".join(out)


async def main_async(url: str, token: str, worker: str, timeout_s: float, strict: bool) -> int:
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

            me = await call("whoami", {})
            print(
                f"as {me['id']} ({me['tier']}); waiting up to {timeout_s:.0f}s for {worker}",
                flush=True,
            )
            d = await run_demo(call, worker, timeout_s, strict=strict, me=me["id"])
    print(render(d))
    return 0 if d.verdict == "PASS" else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument(
        "--url",
        default=os.environ.get("HUB_URL", "http://127.0.0.1:8700").removesuffix("/mcp") + "/mcp",
    )
    ap.add_argument("--worker", default="mini-worker")
    ap.add_argument("--timeout-s", type=float, default=300.0)
    ap.add_argument("--strict", action="store_true")
    a = ap.parse_args(argv)
    from urllib.parse import urlsplit

    u = urlsplit(a.url)
    if not (
        u.scheme == "https"
        or (u.scheme == "http" and (u.hostname or "") in ("127.0.0.1", "localhost", "::1"))
    ):
        print(
            "--url must be https or http on a loopback host (the owner token is sent in a header)",
            file=sys.stderr,
        )
        return 2
    token = os.environ.get("HUB_TOKEN_ADMIN", "")
    if not token:
        print(
            "set HUB_TOKEN_ADMIN (an owner/local token with hub:tasks; never pass it on the command line)",
            file=sys.stderr,
        )
        return 2
    with contextlib.suppress(KeyboardInterrupt):
        return asyncio.run(main_async(a.url, token, a.worker, a.timeout_s, a.strict))
    return 2


if __name__ == "__main__":
    sys.exit(main())
