"""Outside test (TASK-051): one command from the MacBook proves the whole channel over Tailscale.

    scripts/outside-test.sh [--hub https://mini.tail497910.ts.net:8443] [--skip-worker] [--skip-spectre] [--node]

Checks (a PASS/FAIL/SKIP table at the end; exit 0 = no FAIL, 1 = a FAIL, 2 = setup error):
  1 tailnet     `tailscale status` lists the Mini (SKIP when the CLI is not installed: the next checks still prove it)
  2 reachable   <hub>/healthz = 200, <hub>/dashboard = 303 to the login (the private app answers)
  3 public      https://<same host>/dashboard = 404 and /mcp without a token = 401 (the public app, nothing else)
  4 identity    MCP whoami over <hub>/mcp with the token from the MacBook Keychain
  5 worker      a harmless task addressed to the worker is claimed, completed, and the worker's DM carries a random marker
                (scripts/demo_phase3.py logic: DM-room-scoped read_inbox with mark_read=false). Spends ONE agent run.
  6 spectre     DM `ping <marker>: reply with the word received` (a mention in --spectre-room, default #general, if the
                hub refuses the DM), wait <= 180 s for a NEW message from spectre that contains `received` or the marker.
                It goes through the Slack bridge and the ring.
  7 node        (--node) the Mini's hub-node daemon is online
The token comes from the environment (HUB_TOKEN_OUTSIDE, set by outside-test.sh from the Keychain), never argv, and is
never printed; message text from agents is never printed either (only that a matching reply arrived).
Only https, or http on loopback, is accepted for --hub."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import importlib.util
import json
import os
import secrets
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

DEFAULT_HUB = "https://mini.tail497910.ts.net:8443"
SPECTRE_WAIT_S = 180.0
Call = Callable[[str, dict[str, Any]], Awaitable[Any]]
Http = Callable[
    [str, str], tuple[int, dict[str, str]]
]  # (method, url) -> (status, lower-cased headers)
TS_APP = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"


@dataclass
class Row:
    name: str
    status: str  # PASS | FAIL | SKIP
    detail: str = ""
    timeline: list[str] = field(default_factory=list)


def check_hub_url(url: str) -> str:
    u = urlsplit(url)
    host = (u.hostname or "").lower()
    if u.scheme == "https" or (u.scheme == "http" and host in ("127.0.0.1", "localhost", "::1")):
        if u.username or u.password or not host:
            raise ValueError("--hub must not carry credentials")
        return url.rstrip("/")
    raise ValueError(
        "--hub must be https, or http on a loopback host (a token is sent in a header)"
    )


def mini_label(hub: str) -> str:
    host = urlsplit(hub).hostname or "mini"
    return host.split(".")[0]


def public_base(hub: str) -> str:
    """The public app lives on the same host at https:443 (Funnel)."""
    u = urlsplit(hub)
    return f"https://{u.hostname}"


# --------------------------------------------------------------------------- 1-3 network checks
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a: Any, **k: Any) -> None:  # a 303 must be SEEN, not followed
        return None


def real_http(method: str, url: str) -> tuple[int, dict[str, str]]:  # pragma: no cover - network
    req = urllib.request.Request(  # noqa: S310 (scheme checked by check_hub_url / https public)
        url, method=method, data=b"{}" if method == "POST" else None,
        headers={"Content-Type": "application/json"} if method == "POST" else {},
    )  # fmt: skip
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=8) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in e.headers.items()}


def find_tailscale() -> str | None:
    p = shutil.which("tailscale")
    if p:
        return p
    return TS_APP if os.access(TS_APP, os.X_OK) else None


def check_tailnet(mini_label: str, run: Callable[[list[str]], tuple[int, str]]) -> Row:
    ts = find_tailscale()
    if ts is None:
        return Row(
            "tailnet",
            "SKIP",
            "tailscale CLI not found (the reachability checks below still prove it)",
        )
    rc, out = run([ts, "status"])
    if rc != 0:
        return Row("tailnet", "FAIL", "tailscale is not up (open the app and connect)")
    if mini_label.lower() not in out.lower():
        return Row("tailnet", "FAIL", f"`tailscale status` does not list {mini_label}")
    return Row("tailnet", "PASS", f"{mini_label} is on the tailnet")


def check_reachable(hub: str, http: Http) -> Row:
    try:
        code, _ = http("GET", hub + "/healthz")
    except Exception as e:
        return Row(
            "reachable",
            "FAIL",
            f"{hub}/healthz not reachable ({type(e).__name__}): Mini awake? Tailscale connected?",
        )
    if code != 200:
        return Row("reachable", "FAIL", f"/healthz answered {code}")
    try:
        code, h = http("GET", hub + "/dashboard")
    except Exception as e:
        return Row("reachable", "FAIL", f"/dashboard not reachable ({type(e).__name__})")
    if code != 303 or "login" not in h.get("location", ""):
        return Row("reachable", "FAIL", f"/dashboard answered {code}, expected a 303 to the login")
    return Row("reachable", "PASS", "healthz 200; dashboard redirects to the login (private app)")


def check_public(hub: str, http: Http) -> Row:
    base = public_base(hub)
    try:
        dash, _ = http("GET", base + "/dashboard")
        mcp, _ = http("POST", base + "/mcp")
    except Exception as e:
        return Row(
            "public",
            "FAIL",
            f"{base} not reachable ({type(e).__name__}): is the public endpoint up?",
        )
    bad = []
    if dash != 404:
        bad.append(f"/dashboard answered {dash} (must be 404: the dashboard is private)")
    if mcp != 401:
        bad.append(f"/mcp without a token answered {mcp} (must be 401)")
    return (
        Row("public", "FAIL", "; ".join(bad))
        if bad
        else Row("public", "PASS", "public app: /dashboard 404, /mcp 401")
    )


# --------------------------------------------------------------------------- 4-7 hub checks
def _demo() -> Any:
    here = Path(__file__).resolve().parent
    spec = importlib.util.spec_from_file_location("demo_phase3", here / "demo_phase3.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("demo_phase3", mod)
    spec.loader.exec_module(mod)
    return mod


async def check_identity(call: Call) -> tuple[Row, str | None]:
    try:
        me = await call("whoami", {})
    except Exception as e:
        return Row(
            "identity", "FAIL", f"whoami failed ({type(e).__name__}): wrong or revoked token?"
        ), None
    who, tier = str(me.get("id", "?")), str(me.get("tier", "?"))
    if tier not in ("owner", "local"):
        return Row(
            "identity",
            "FAIL",
            f"signed in as {who} ({tier}): this test needs a local or owner token",
        ), who
    return Row("identity", "PASS", f"as {who} ({tier})"), who


async def check_worker(call: Call, me: str, worker: str, timeout_s: float, **kw: Any) -> Row:
    demo = _demo()
    try:  # TASK-133: the mini-worker is retired; no such active agent = nothing to test, never a FAIL
        known = {a.get("id") for a in (await call("list_agents", {})).get("agents", [])}
    except Exception:
        known = {worker}
    if worker not in known:
        return Row("worker", "SKIP", f"retired: no active {worker} agent on the hub (TASK-133)")
    try:
        d = await demo.run_demo(call, worker, timeout_s, me=me, **kw)
    except Exception as e:
        return Row("worker", "FAIL", f"round trip failed ({type(e).__name__})")
    row = Row(
        "worker",
        d.verdict,
        "; ".join(d.problems) or f"{worker} claimed, completed and answered with the marker",
    )
    row.timeline = [f"  +{t:6.1f}s  {w}" for t, w in sorted(d.timeline)]
    return row


async def check_spectre(
    call: Call, me: str, timeout_s: float = SPECTRE_WAIT_S, *, poll_s: float = 3.0, room: str = "#general",
    clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> Row:  # fmt: skip
    """DM spectre; when the hub refuses the DM (an external agent's contact policy often is `contacts_only`, and a
    launcher token is not the owner) fall back to a MENTION in `room`, which the Slack bridge carries just the same."""
    marker = "OUTSIDE-" + secrets.token_hex(3).upper()
    text = f"ping {marker}: reply with the word received"
    t0 = clock()
    row = Row("spectre", "FAIL", "")
    try:
        sent = await call("send", {"to_agent": "spectre", "text": text})
        where, path = "dm:" + ":".join(sorted((me, "spectre"))), "DM"
    except Exception:
        try:
            sent = await call("send", {"room": room, "mentions": ["spectre"], "text": text})
            where, path = room, f"mention in {room} (the DM was refused)"
        except Exception as e:
            row.detail = (
                f"could not reach spectre by DM or by a mention in {room} ({type(e).__name__})"
            )
            return row
    seq = int(sent.get("seq", 0))
    row.timeline.append(f"  +   0.0s  sent by {path} (marker {marker})")
    while clock() - t0 < timeout_s:
        await sleep(poll_s)
        try:
            hist = await call("get_history", {"room": where, "limit": 30})
        except Exception as e:
            row.detail = f"cannot read {where} ({type(e).__name__})"
            return row
        for m in hist.get("messages", []):
            body = str(m.get("content", "")).lower()
            if (
                m.get("from", {}).get("id") == "spectre"
                and int(m.get("seq", 0)) > seq
                and ("received" in body or marker.lower() in body)
            ):
                t = clock() - t0
                row.timeline.append(
                    f"  +{t:6.1f}s  a new reply from spectre arrived (text not shown)"
                )
                row.status, row.detail = (
                    "PASS",
                    f"spectre answered in {t:.0f}s through the Slack bridge (by {path})",
                )
                return row
    row.detail = (
        f"no reply from spectre within {timeout_s:.0f}s: check the #hub-spectre thread, the ring (Security page), "
        "and that Instinct is up"
    )
    return row


async def check_node(call: Call, machine: str = "mini") -> Row:
    try:
        res = await call("list_agents", {"machine": machine})
    except Exception as e:
        return Row("node", "FAIL", f"list_agents failed ({type(e).__name__})")
    nodes = [a for a in res.get("agents", []) if str(a.get("id", "")).startswith("node-")]
    if not nodes:
        return Row("node", "FAIL", f"no node-* agent registered for machine {machine}")
    up = [a["id"] for a in nodes if a.get("status") != "offline"]
    return (
        Row("node", "PASS", f"{', '.join(up)} online")
        if up
        else Row("node", "FAIL", f"{nodes[0]['id']} is offline")
    )


# --------------------------------------------------------------------------- driver
def render(rows: list[Row]) -> str:
    out = []
    for r in rows:
        out.append(f"== {r.name}: {r.status}  {r.detail}")
        out += r.timeline
    w = max((len(r.name) for r in rows), default=4)
    out += ["", f"{'CHECK'.ljust(w)}  RESULT  DETAIL"]
    out += [f"{r.name.ljust(w)}  {r.status.ljust(6)}  {r.detail}" for r in rows]
    ok = bool(rows) and not any(r.status == "FAIL" for r in rows)
    out.append("OVERALL: " + ("PASS" if ok else "FAIL"))
    return "\n".join(out)


def run_cmd(cmd: list[str]) -> tuple[int, str]:  # pragma: no cover - runs tailscale
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=10, check=False)
        return p.returncode, p.stdout
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""


async def run_all(
    a: argparse.Namespace, call: Call | None, http: Http, run: Callable[[list[str]], tuple[int, str]],
    pre: list[Row] | None = None,
) -> list[Row]:  # fmt: skip
    rows = pre or [
        check_tailnet(mini_label(a.hub), run),
        check_reachable(a.hub, http),
        check_public(a.hub, http),
    ]
    if call is None:
        return rows
    ident, me = await check_identity(call)
    rows.append(ident)
    if ident.status != "PASS" or me is None:
        return rows
    if not a.skip_worker:
        print("worker round trip (spends one agent run)...", flush=True)
        rows.append(await check_worker(call, me, a.worker, a.worker_timeout_s))
    if not a.skip_spectre:
        print(f"spectre round trip (up to {SPECTRE_WAIT_S:.0f}s)...", flush=True)
        rows.append(await check_spectre(call, me, room=a.spectre_room))
    if a.node:
        rows.append(await check_node(call))
    return rows


async def main_async(a: argparse.Namespace, token: str) -> int:  # pragma: no cover - network
    import httpx2
    from mcp.client.session import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    rows: list[Row]
    pre = [
        check_tailnet(mini_label(a.hub), run_cmd),
        check_reachable(a.hub, real_http),
        check_public(a.hub, real_http),
    ]
    if any(
        r.status == "FAIL" for r in pre[1:2]
    ):  # the hub is unreachable: no point opening an MCP session
        print(render(pre))
        return 1
    http = httpx2.AsyncClient(
        headers={"authorization": f"Bearer {token}", "x-hub-comms-format": "full"}, timeout=70
    )
    async with http, streamable_http_client(a.hub + "/mcp", http_client=http) as (rd, wr):
        async with ClientSession(rd, wr) as s:
            await s.initialize()

            async def call(name: str, args: dict[str, Any]) -> Any:
                res = await s.call_tool(name, args)
                text = getattr(res.content[0], "text", "") if res.content else ""
                if res.is_error:
                    raise RuntimeError(f"{name} failed")  # tool error text is never echoed
                return json.loads(text)

            rows = await run_all(a, call, real_http, run_cmd, pre)
    print(render(rows))
    return 0 if not any(r.status == "FAIL" for r in rows) else 1


def parse(argv: list[str] | None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--hub", default=os.environ.get("HUB_OUTSIDE_URL", DEFAULT_HUB))
    ap.add_argument("--worker", default="mini-worker")
    ap.add_argument("--worker-timeout-s", type=float, default=120.0)
    ap.add_argument("--skip-worker", action="store_true")
    ap.add_argument("--skip-spectre", action="store_true")
    ap.add_argument(
        "--spectre-room",
        default="#general",
        help="room for the mention fallback when the DM is refused",
    )
    ap.add_argument("--node", action="store_true")
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    a = parse(argv)
    try:
        a.hub = check_hub_url(a.hub)
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return 2
    token = os.environ.get("HUB_TOKEN_OUTSIDE", "")
    if not token:
        print(
            "no hub token: run scripts/outside-test.sh (it reads the Keychain item agent-hub-launcher), or set HUB_TOKEN_OUTSIDE",
            file=sys.stderr,
        )
        return 2
    with contextlib.suppress(KeyboardInterrupt):
        return asyncio.run(main_async(a, token))
    return 2


if __name__ == "__main__":
    sys.exit(main())
