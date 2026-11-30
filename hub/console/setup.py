"""Setup checklist ("Connect your apps", TASK-057): which of Ayman's apps and devices are onboarded, built from LIVE
data (hub.db plus a cached read of the Tailscale forwards and sshd). The instructions are constants kept short with a
pointer to the runbook; nothing here shows a token, a wake target or the ntfy topic (it never reads the wake target:
only its `type`). Statuses: done | todo | optional (not counted) | unknown (a probe could not tell)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from hub.console.service import ago
from hub.db.conn import Database

SEEN_DAYS = 7
REMOTE_TTL_S = 120.0
PROBE_TIMEOUT_S = 5.0  # each probe command
PAGE_WAIT_S = 0.15  # how long the Setup page waits for the very first probe
OVERALL_TIMEOUT_S = 8.0  # the whole probe, for an injected or misbehaving one
COUNT_TTL_S = 30.0
REPO = Path(__file__).resolve().parents[2]
SCRIPTS = REPO / "scripts"
RB = "docs/runbooks/"
KEYCHAIN_NOTE = "The topic is in Keychain Access: item agent-infra-ntfy-topic, account ayman (this page never shows it)."

# (key, label, agent kind, where to paste the URL, counted in "steps left")
APPS: tuple[tuple[str, str, str, str, bool], ...] = (
    ("claude-ai", "Claude (claude.ai web, desktop, mobile)", "claude_app",
     "Settings > Connectors > Add custom connector, name \"Agent Hub\"", True),
    ("chatgpt", "ChatGPT", "chatgpt",
     "Settings > Connectors > Developer mode / custom MCP server (only if your plan shows it)", False),
    ("gemini", "Gemini app", "gemini",
     "Custom apps > MCP URL (US, personal account, OAuth; only if your plan offers it)", False),
    ("perplexity", "Perplexity", "perplexity",
     "Settings > Connectors > Add custom remote connector (Pro/Max; only if your plan offers it)", False),
)  # fmt: skip
SEEN_SQL = (
    "COALESCE((SELECT MAX(t.last_used_at) FROM tokens t WHERE t.agent_id = a.id), '')",
    "COALESCE(p.heartbeat_at, '')",
    "CASE WHEN a.lifecycle != 'permanent' THEN a.created_at ELSE '' END",
)


def _cutoff(now: datetime | None = None) -> str:
    t = (now or datetime.now(UTC)) - timedelta(days=SEEN_DAYS)
    return t.isoformat(timespec="milliseconds").replace("+00:00", "Z")


async def _seen(
    db: Database, kind: str, machine: str | None, now: datetime | None
) -> tuple[int, str | None]:
    """(how many agents of that kind [on that machine] were seen in the last 7 days, newest sighting).
    Non-revoked agents, plus session agents (their rows are the evidence of a session that ran)."""
    ev = f"MAX({', '.join(SEEN_SQL)})"  # SQLite scalar MAX of several values
    where = "a.kind = ? AND (a.revoked_at IS NULL OR a.lifecycle = 'session')"
    args: list[Any] = [kind]
    if machine:
        where += " AND a.machine = ?"
        args.append(machine)
    rows = await db.fetchall(
        f"SELECT {ev} AS seen FROM agents a LEFT JOIN presence p ON p.agent_id = a.id WHERE {where}",
        tuple(args),
    )
    cut = _cutoff(now)
    seen = sorted(r["seen"] for r in rows if r["seen"] and r["seen"] >= cut)
    return len(seen), (seen[-1] if seen else None)


def _item(key: str, label: str, state: str, summary: str, **kw: Any) -> dict[str, Any]:
    return {"key": key, "label": label, "state": state, "summary": summary, "steps": kw.get("steps", []),
            "commands": kw.get("commands", []), "runbook": kw.get("runbook", ""), "href": kw.get("href", ""),
            "counted": kw.get("counted", True)}  # fmt: skip


def public_url(app_state: Any) -> str | None:
    s = app_state.settings
    base = (s.public_base_url or "").strip().rstrip("/")
    if not (s.public_enabled and base.startswith("https://")):
        return None
    return base


async def apps_section(db: Database, app_state: Any, now: datetime | None) -> list[dict[str, Any]]:
    base = public_url(app_state)
    oauth_on = bool(app_state.settings.public_oauth_enabled)
    out = []
    for key, label, kind, where, counted in APPS:
        n, last = await _seen(db, kind, None, now)
        if n:
            out.append(
                _item(
                    key,
                    label,
                    "done",
                    f"connected: {n} agent(s), last seen {ago(last)} ago",
                    counted=counted,
                )
            )
            continue
        if base is None:
            out.append(_item(key, label, "todo" if counted else "optional",
                             "not connected, and the public endpoint is not configured yet",
                             steps=["Turn on the public endpoint first (HUB_PUBLIC_ENABLED, HUB_PUBLIC_BASE_URL)."],
                             runbook=RB + "phase4-public-endpoint.md", counted=counted))  # fmt: skip
            continue
        steps = [f"In the app: {where}.", "Connector URL (hub tools): the URL below.",
                 "The app shows a waiting page with a 6-character code."]  # fmt: skip
        if oauth_on:
            steps.append(
                "Open the Security page here, match the code and host, pick scopes, Approve."
            )
        else:
            steps.append(
                "The hub's OAuth server is off (HUB_PUBLIC_OAUTH_ENABLED): enable it before this app can connect."
            )
        out.append(_item(key, label, "todo" if counted else "optional", "not connected yet", steps=steps,
                         commands=[base + "/mcp"], runbook=RB + "phase4-public-endpoint.md",
                         href="/dashboard/security", counted=counted))  # fmt: skip
    return out


async def macbook_section(db: Database, now: datetime | None) -> list[dict[str, Any]]:
    node, node_last = await _seen(db, "sdk_worker", "macbook", now)
    cc, cc_last = await _seen(db, "claude_code", "macbook", now)
    out = []
    setup_cmds = ["scripts/setup-macbook.sh --dry-run", "scripts/setup-macbook.sh"]
    if node:
        out.append(_item("macbook-node", "MacBook: hub-node and launcher", "done",
                         f"seen: {node} agent(s) on machine macbook, last {ago(node_last)} ago"))  # fmt: skip
    else:
        out.append(_item("macbook-node", "MacBook: hub-node and launcher", "todo",
                         "no MacBook agent seen in the last 7 days",
                         steps=["On the MacBook, run the setup script (it asks for two tokens you create on the Mini).",
                                "Then prove it from outside with the outside test."],
                         commands=[*setup_cmds, "scripts/outside-test.sh"], runbook=RB + "macbook.md"))  # fmt: skip
    if cc:
        out.append(_item("macbook-cc", "MacBook: Claude Code sessions", "done",
                         f"seen: {cc} session agent(s), last {ago(cc_last)} ago"))  # fmt: skip
    else:
        out.append(_item("macbook-cc", "MacBook: Claude Code sessions", "todo",
                         "no Claude Code session from the MacBook in the last 7 days",
                         steps=["After the setup script, start `claude` in a project: the agent-hub plugin registers the session."],
                         runbook=RB + "macbook.md"))  # fmt: skip
    return out


async def ntfy_section(db: Database) -> dict[str, Any]:
    row = await db.fetchone("SELECT wake FROM agents WHERE id = 'ayman' AND revoked_at IS NULL")
    kind = None
    try:
        w = json.loads(row["wake"]) if row and row["wake"] else None
        kind = w.get("type") if isinstance(w, dict) else None
    except ValueError:
        pass
    if kind == "ntfy":
        return _item("ntfy", "Phone alerts (ntfy)", "done",
                     "wake configured for ayman. Subscribe to your topic in the ntfy app (the hub cannot see whether you did). "
                     + KEYCHAIN_NOTE, runbook=RB + "wake-http.md")  # fmt: skip
    return _item("ntfy", "Phone alerts (ntfy)", "todo", "no ntfy wake is configured for ayman",
                 steps=["Install the ntfy app, pick a long random topic, set HUB_WAKE_HTTP_HOSTS, set ayman's wake (admin).",
                        "Subscribe to the topic in the app. The topic is effectively a password. " + KEYCHAIN_NOTE],
                 runbook=RB + "wake-http.md")  # fmt: skip


async def _run_argv(argv: list[str]) -> tuple[int, str]:
    """Run one probe command with a hard timeout; a hung one is killed with its whole process group (the expose script
    spawns `tailscale`), never waited for."""
    env = {
        k: os.environ[k] for k in ("PATH", "HOME", "TAILSCALE_BIN", "SSHD_BIN") if k in os.environ
    }
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, env=env, start_new_session=True,
        )  # fmt: skip
    except OSError:
        return 2, ""
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), PROBE_TIMEOUT_S)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
        with contextlib.suppress(Exception):
            await asyncio.wait_for(proc.wait(), 2)
        return 2, ""
    return proc.returncode or 0, out.decode(errors="replace").strip()


async def default_remote_probe() -> dict[str, Any]:
    """The two probes run IN PARALLEL, each with its own short timeout (PROBE_TIMEOUT_S)."""
    (rc, text), (rc2, _) = await asyncio.gather(
        _run_argv([str(SCRIPTS / "tailscale-expose.sh"), "ports"]),
        _run_argv([sys.executable, str(SCRIPTS / "tailscale_expose_check.py"), "sshd-auth"]),
    )
    ports = dict(x.split("=", 1) for x in text.split() if "=" in x) if rc == 0 else {}
    return {"ssh": ports.get("ssh"), "vnc": ports.get("vnc"), "sshd": rc2}


async def _call_probe(fn: Any) -> dict[str, Any]:
    if asyncio.iscoroutinefunction(fn):
        return await asyncio.wait_for(fn(), OVERALL_TIMEOUT_S)
    return await asyncio.wait_for(
        asyncio.to_thread(fn), OVERALL_TIMEOUT_S
    )  # an injected sync probe


async def remote_state(app_state: Any, wait: float | None = None) -> dict[str, Any]:
    """Cached for REMOTE_TTL_S and SINGLE-FLIGHT: concurrent page loads share one probe run, and a hung tailscale
    costs a caller at most OVERALL_TIMEOUT_S (then it shows "unknown"), never a stuck request.

    With `wait` (the page: a tap on its tab) the caller is not held for the probe: the last answer comes back at once while
    the next one runs behind it, and with none yet it waits that long at most."""
    st = getattr(app_state, "setup_remote_state", None)
    if st is None:
        st = app_state.setup_remote_state = {"at": None, "val": {}, "task": None}
    now_ = time.monotonic()
    if st["at"] is not None and now_ - st["at"] < REMOTE_TTL_S:
        return st["val"]
    if st["task"] is None or st["task"].done():
        fn = getattr(app_state, "setup_probe", None) or default_remote_probe

        async def refresh() -> dict[str, Any]:
            try:
                val = await _call_probe(fn)
            except Exception:  # a broken or hung probe shows "unknown", never an error page
                val = {}
            st["val"], st["at"] = val, time.monotonic()
            return val

        st["task"] = asyncio.ensure_future(refresh())
    if wait is not None and st["at"] is not None:
        return st["val"]  # the page asks again every 15 s
    try:
        return await asyncio.wait_for(
            asyncio.shield(st["task"]), OVERALL_TIMEOUT_S + 1 if wait is None else wait
        )
    except Exception:
        return {}


async def remote_section(app_state: Any, wait: float | None = None) -> list[dict[str, Any]]:
    r = await remote_state(app_state, wait)
    out = []
    for key, label, port in (
        ("ssh", "Remote login (ssh)", "ssh"),
        ("vnc", "Screen sharing (VNC)", "vnc"),
    ):
        v = r.get(port)
        state = "done" if v == "on" else ("optional" if v == "off" else "unknown")
        text = {"done": "forwarded on the tailnet", "optional": "not forwarded (optional)",
                "unknown": "could not be checked from here"}[state]  # fmt: skip
        out.append(_item(key, label, state, text, counted=False, runbook=RB + "remote-access.md",
                         commands=[] if state == "done" else ["scripts/tailscale-expose.sh apply --ssh --vnc"]))  # fmt: skip
    sshd = r.get("sshd")
    if r.get("ssh") == "on":
        if sshd == 0:
            out.append(
                _item("sshd", "sshd is key-only", "done", "password login is off", counted=False)
            )
        elif sshd == 1:
            out.append(_item("sshd", "sshd allows password login", "todo",
                             "any tailnet node that reaches :22 may guess it: set PasswordAuthentication no and "
                             "KbdInteractiveAuthentication no, and narrow the forward with a tailnet ACL to the MacBook (NU-17)",
                             counted=False, runbook=RB + "remote-access.md"))  # fmt: skip
        else:
            out.append(
                _item(
                    "sshd",
                    "sshd key-only check",
                    "unknown",
                    "could not read the effective sshd config",
                    counted=False,
                )
            )
    return out


async def setup_view(
    db: Database, app_state: Any, now: datetime | None = None, wait: float | None = None
) -> dict[str, Any]:
    sections = [
        {"title": "Cloud apps", "blurb": "Connect them to the public MCP endpoint; you approve each one on the Security page.",
         "items": await apps_section(db, app_state, now)},
        {"title": "MacBook", "blurb": "", "items": await macbook_section(db, now)},
        {"title": "Alerts", "blurb": "", "items": [await ntfy_section(db)]},
        {"title": "Remote login", "blurb": "Optional; checked from the Mini and cached for two minutes.",
         "items": await remote_section(app_state, wait)},
    ]  # fmt: skip
    items = [i for s in sections for i in s["items"]]
    left = sum(1 for i in items if i["counted"] and i["state"] == "todo")
    return {"sections": sections, "left": left, "public_url": public_url(app_state)}


async def steps_left(db: Database, app_state: Any) -> int:
    """Cheap count for the needs-you list: database only (no probe), cached 30 s. Remote login is optional and not counted."""
    t = time.monotonic()
    hit = getattr(app_state, "setup_left_cache", None)
    if hit and t - hit[0] < COUNT_TTL_S:
        return int(hit[1])
    items = [
        *await apps_section(db, app_state, None),
        *await macbook_section(db, None),
        await ntfy_section(db),
    ]
    n = sum(1 for i in items if i["counted"] and i["state"] == "todo")
    app_state.setup_left_cache = (t, n)
    return n
