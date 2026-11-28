"""Hub latency + load proof (TASK-074): Phase 1 "wait_for_message returns within a second", under N agents.

    uv run python scripts/hub-load.py [--agents 20] [--msgs 200] [--out result.json]        # default: its OWN throwaway dev hub
    HUB_LOAD_TOKENS_FILE=... uv run python scripts/hub-load.py --url http://127.0.0.1:8700 --i-mean-prod [--pid PID]

DEV (default): a temp dir, a fresh SQLite db, N dev agents (load-0..), a uvicorn child on a free 127.0.0.1 port; torn down
at the end. Nothing of the real hub (its db, .env, HUB_* variables, tokens) is read or touched.
PROD: only with --url AND --i-mean-prod, and tokens for >= 2 EXISTING agents from the file named by --tokens-file or
HUB_LOAD_TOKENS_FILE (one token per line, mode 0600; never on argv). It posts load-test DMs and one room under those agents.

Scenario: every agent long-polls wait_for_message; the M DMs are spread over the agents as senders (a sender stays under the
30 sends/min limit when M/N <= 30; with very few agents the hop breaker also trips), plus ONE room fan-out from agent 0 to everyone else. Latency = from just before `send`
to the moment the recipient's wait_for_message returned it (one clock, this process). 429s and hop-breaker 409s are the hub's limits working:
reported, not failures. PASS = p95 < 1 s, nothing lost or duplicated, no unexpected error. Exit 0 PASS, 1 FAIL, 2 usage.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(
    0, str(REPO)
)  # `uv run python scripts/x.py` puts scripts/ on sys.path, not the repo

P95_LIMIT_S = 1.0
TAG = "LOAD"


def percentile(values: list[float], p: float) -> float:
    """Nearest-rank percentile (p in 0..100) of a non-empty list."""
    if not values:
        raise ValueError("no values")
    s = sorted(values)
    k = max(1, -(-len(s) * p // 100))  # ceil(len * p / 100)
    return s[min(int(k), len(s)) - 1]


def plan_sends(agents: int, msgs: int) -> list[tuple[int, int, int]]:
    """(index, sender, recipient) for each DM: senders round-robin, recipients rotate; never to oneself."""
    if agents < 2:
        raise ValueError("need at least 2 agents")
    out = []
    for i in range(msgs):
        s = i % agents
        r = (s + 1 + (i // agents) % (agents - 1)) % agents
        out.append((i, s, r))
    return out


def summarize(
    *,
    latencies: list[float],
    sent_ok: int,
    expected: int,
    duplicates: int,
    rate_limited: int,
    hop_blocked: int = 0,
    errors: list[str],
    p95_limit_s: float = P95_LIMIT_S,
) -> dict[str, Any]:
    """The verdict. `expected` = deliveries that had to happen; lost = expected - distinct delivered."""
    delivered = len(latencies)
    lost = max(0, expected - delivered)
    res: dict[str, Any] = {
        "sent_ok": sent_ok,
        "expected_deliveries": expected,
        "delivered": delivered,
        "lost": lost,
        "duplicates": duplicates,
        "rate_limited": rate_limited,
        "hop_blocked": hop_blocked,
        "errors": len(errors),
        "error_samples": errors[:5],
    }
    if latencies:
        res.update({f"p{p}_ms": round(percentile(latencies, p) * 1000, 1) for p in (50, 95, 99)})
        res["max_ms"] = round(max(latencies) * 1000, 1)
    res["p95_limit_ms"] = round(p95_limit_s * 1000)
    res["pass"] = bool(
        latencies
        and percentile(latencies, 95) < p95_limit_s
        and lost == 0
        and duplicates == 0
        and not errors
    )
    return res


def rss_mb(pid: int | None) -> float | None:
    if not pid:
        return None
    try:
        out = subprocess.run(
            ["ps", "-o", "rss=", "-p", str(pid)], capture_output=True, text=True, timeout=5
        ).stdout
        return round(int(out.strip()) / 1024, 1)
    except (ValueError, OSError, subprocess.SubprocessError):
        return None


def table(res: dict[str, Any]) -> str:
    rows = [
        ("mode / agents / msgs", f"{res['mode']} / {res['agents']} / {res['msgs']}"),
        (
            "sent ok / delivered / expected",
            f"{res['sent_ok']} / {res['delivered']} / {res['expected_deliveries']}",
        ),
        ("lost / duplicates / errors", f"{res['lost']} / {res['duplicates']} / {res['errors']}"),
        (
            "429 rate limits / hop breaker (working)",
            f"{res['rate_limited']} / {res['hop_blocked']}",
        ),
        (
            "latency p50 / p95 / p99 / max (ms)",
            " / ".join(str(res.get(k, "-")) for k in ("p50_ms", "p95_ms", "p99_ms", "max_ms")),
        ),
        ("hub RSS before -> after (MB)", f"{res['rss_before_mb']} -> {res['rss_after_mb']}"),
        ("wall time (s)", str(res["wall_s"])),
    ]
    w = max(len(k) for k, _ in rows)
    lines = [f"{k:<{w}}  {v}" for k, v in rows]
    lines += [f"  error: {e}" for e in res["error_samples"]]
    lines.append(f"{'PASS' if res['pass'] else 'FAIL'} (p95 limit {res['p95_limit_ms']} ms)")
    return "\n".join(lines)


# ---- MCP plumbing ----


@contextlib.asynccontextmanager
async def connect(url: str, token: str) -> AsyncIterator[Any]:
    import httpx2
    from mcp.client.session import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    http = httpx2.AsyncClient(
        headers={"authorization": f"Bearer {token}", "x-hub-comms-format": "full"}, timeout=70
    )
    async with http, streamable_http_client(url, http_client=http) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            yield s


class ToolFailed(Exception):
    pass


async def call(s: Any, name: str, args: dict[str, Any]) -> Any:
    res = await s.call_tool(name, args)
    text = res.content[0].text if res.content else ""
    if res.is_error:
        raise ToolFailed(text)
    return json.loads(text)


async def run_load(
    url: str, tokens: list[str], msgs: int, *, pid: int | None, drain_s: float, mode: str
) -> dict[str, Any]:
    n = len(tokens)
    plan = plan_sends(n, msgs)
    t_start = time.perf_counter()
    rss_before = rss_mb(pid)
    errors: list[str] = []
    rate_limited = 0
    hop_blocked = 0
    sent_ok = 0
    recv: dict[tuple[str, int], float] = {}  # (idx or "R", receiver) -> latency s
    duplicates = 0
    expected: set[tuple[str, int]] = set()
    stop = asyncio.Event()

    async with contextlib.AsyncExitStack() as stack:
        sess = [await stack.enter_async_context(connect(url, t)) for t in tokens]
        ids = [(await call(s, "whoami", {}))["id"] for s in sess]

        async def receiver(me: int) -> None:
            nonlocal duplicates
            while not stop.is_set():
                try:
                    got = await call(sess[me], "wait_for_message", {"timeout_s": 5})
                except ToolFailed as e:
                    errors.append(f"agent {me} wait_for_message: {e}")
                    await asyncio.sleep(0.2)
                    continue
                now = time.perf_counter()
                for m in got["messages"]:
                    parts = str(m.get("content", "")).split("|")
                    if len(parts) != 3 or parts[0] != TAG:
                        continue  # not ours (e.g. a welcome message)
                    key = (parts[1], me)
                    if key in recv:
                        duplicates += 1
                    else:
                        recv[key] = now - float(parts[2])

        async def send(sender: int, args: dict[str, Any], key: str, receivers: list[int]) -> None:
            nonlocal sent_ok, rate_limited, hop_blocked
            try:
                await call(
                    sess[sender], "send", {**args, "text": f"{TAG}|{key}|{time.perf_counter()!r}"}
                )
            except ToolFailed as e:
                if "429:" in str(e):
                    rate_limited += 1
                elif "409:" in str(e) and "hop" in str(e):
                    hop_blocked += 1  # the hop breaker (a reply chain reached HOP_LIMIT): a limit working, not a failure
                else:
                    errors.append(f"send {key}: {e}")
                return
            sent_ok += 1
            expected.update((key, r) for r in receivers)

        async def run_sender(me: int) -> None:
            for idx, s, r in plan:
                if s == me:
                    await send(me, {"to_agent": ids[r]}, str(idx), [r])

        rx = [asyncio.create_task(receiver(i)) for i in range(n)]
        try:
            await asyncio.sleep(
                0.5
            )  # every receiver is parked in wait_for_message before the first send
            others = [i for i in range(n) if i != 0]
            try:
                room = await call(
                    sess[0],
                    "create_room",
                    {
                        "name": f"load-{os.getpid()}-{int(time.time())}",
                        "members": [ids[i] for i in others],
                    },
                )
            except ToolFailed as e:
                errors.append(f"create_room: {e}")
            else:
                await send(0, {"room": room["id"]}, "R", others)
            await asyncio.gather(*(run_sender(i) for i in range(n)))
            end = time.monotonic() + drain_s
            while time.monotonic() < end and not expected <= recv.keys():  # noqa: ASYNC110 (a deadline poll over a dict)
                await asyncio.sleep(0.05)
        finally:
            stop.set()
            for t in rx:
                t.cancel()
            await asyncio.gather(*rx, return_exceptions=True)

    res = summarize(
        latencies=[v for k, v in recv.items() if k in expected],
        sent_ok=sent_ok,
        expected=len(expected),
        duplicates=duplicates,
        rate_limited=rate_limited,
        hop_blocked=hop_blocked,
        errors=errors,
    )
    res.update(
        mode=mode, agents=n, msgs=msgs, rss_before_mb=rss_before, rss_after_mb=rss_mb(pid),
        wall_s=round(time.perf_counter() - t_start, 1),
    )  # fmt: skip
    return res


# ---- the throwaway dev hub ----


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


async def make_dev_tokens(db_path: str, n: int) -> list[str]:
    from hub.agents import service
    from hub.auth import scopes as sc
    from hub.db.conn import Database
    from hub.db.migrate import migrate, seed

    db = await Database.open(db_path)
    try:
        await migrate(db)
        await seed(db)
        want = sorted(sc.TIER_MAX_SCOPES["local"] - {"agents:spawn"})
        out = []
        for i in range(n):
            c = await service.create_permanent(
                db, "hub-load", id=f"load-{i}", kind="sdk_worker", tier="local", scopes=want
            )
            out.append(c.token)
        return out
    finally:
        await db.close()


@contextlib.contextmanager
def dev_hub(workdir: Path, port: int) -> Any:
    """uvicorn child on 127.0.0.1:<port> with ONLY the env it needs (no HUB_* from the caller), cwd = the temp dir (so no .env)."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HUB_", "BRAIN_"))}
    env.update(HUB_DB_PATH=str(workdir / "hub.db"), HUB_PORT=str(port), PYTHONPATH=str(REPO))
    log = (workdir / "hub.log").open("w")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "hub.app:app", "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
        cwd=workdir, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
    )  # fmt: skip
    try:
        yield proc
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGTERM)  # our own child's process group only
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(5)
        log.close()


def wait_healthy(port: int, proc: subprocess.Popen[Any], log: Path, timeout: float = 30) -> None:
    import urllib.request

    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if proc.poll() is not None:
            raise SystemExit(f"dev hub exited early:\n{log.read_text()[-800:]}")
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=2) as r:
                if r.status == 200:
                    return
        except OSError:
            time.sleep(0.2)
    raise SystemExit(f"dev hub did not become healthy in {timeout}s:\n{log.read_text()[-800:]}")


def read_tokens(path: str) -> list[str]:
    p = Path(path)
    mode = stat.S_IMODE(p.stat().st_mode)
    if mode & 0o077:
        raise SystemExit(f"{p}: tokens file must be mode 0600 (is {oct(mode)})")
    toks = [x.strip() for x in p.read_text().splitlines() if x.strip() and not x.startswith("#")]
    if len(toks) < 2:
        raise SystemExit(f"{p}: need at least 2 tokens (one per line)")
    return toks


def parse(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Hub latency + load proof (dev hub by default).")
    ap.add_argument("--agents", type=int, default=20)
    ap.add_argument("--msgs", type=int, default=200)
    ap.add_argument("--dev", action="store_true", help="own throwaway dev hub (the default)")
    ap.add_argument("--url", help="an EXISTING hub (needs --i-mean-prod and a tokens file)")
    ap.add_argument(
        "--i-mean-prod",
        action="store_true",
        help="required with --url: this posts load-test messages there",
    )
    ap.add_argument(
        "--tokens-file",
        default=os.environ.get("HUB_LOAD_TOKENS_FILE"),
        help="0600 file, one token per line (with --url)",
    )
    ap.add_argument("--pid", type=int, help="hub pid for the RSS numbers (with --url)")
    ap.add_argument(
        "--drain-s", type=float, default=15, help="how long to wait for the last deliveries"
    )
    ap.add_argument("--out", help="write the JSON result here")
    return ap.parse_args(argv)


def usage_error(a: argparse.Namespace) -> str | None:
    if a.agents < 2 or a.msgs < 1:
        return "--agents must be >= 2 and --msgs >= 1"
    if a.url and a.dev:
        return "--url and --dev are exclusive"
    if a.url and not a.i_mean_prod:
        return "refusing to touch an existing hub without --i-mean-prod (the default is a throwaway dev hub: drop --url)"
    if a.i_mean_prod and not a.url:
        return "--i-mean-prod only makes sense with --url"
    if a.url and not a.tokens_file:
        return "--url needs --tokens-file (or HUB_LOAD_TOKENS_FILE): tokens never go on argv"
    return None


async def main(argv: list[str] | None = None) -> int:
    a = parse(argv)
    err = usage_error(a)
    if err:
        print(f"hub-load: {err}", file=sys.stderr)
        return 2
    if a.url:
        url = a.url.rstrip("/")
        url = url if url.endswith("/mcp") else url + "/mcp"
        res = await run_load(
            url, read_tokens(a.tokens_file), a.msgs, pid=a.pid, drain_s=a.drain_s, mode="url"
        )
    else:
        with tempfile.TemporaryDirectory(prefix="hub-load-") as tmp:
            work = Path(tmp)
            tokens = await make_dev_tokens(str(work / "hub.db"), a.agents)
            port = free_port()
            with dev_hub(work, port) as proc:
                wait_healthy(port, proc, work / "hub.log")
                res = await run_load(
                    f"http://127.0.0.1:{port}/mcp",
                    tokens,
                    a.msgs,
                    pid=proc.pid,
                    drain_s=a.drain_s,
                    mode="dev",
                )
    print(table(res))
    if a.out:
        Path(a.out).write_text(json.dumps(res, indent=2) + "\n")  # noqa: ASYNC240
    return 0 if res["pass"] else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
