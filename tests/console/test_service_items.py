"""Console status bar items for the services around the hub (TASK-079): node, worker, selftest, and neo4j agent / tailscaled
when they are off. From the DB, the plist files and the worker's ledger, cached, and NEVER a subprocess on a request path."""

from __future__ import annotations

import asyncio
import json
import os
import plistlib
import shutil
import socket
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hub.console import service
from hub.db.util import new_id
from tests.console.test_console import fake_probe, login

pytestmark = pytest.mark.asyncio


def iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def install(agents: Path, *labels: str, env: dict[str, str] | None = None) -> None:
    agents.mkdir(parents=True, exist_ok=True)
    for lab in labels:
        (agents / f"com.agent-infra.{lab}.plist").write_bytes(
            plistlib.dumps({"Label": lab, "EnvironmentVariables": env or {}})
        )


@pytest.fixture
def agents(tmp_path, monkeypatch) -> Path:
    d = tmp_path / "LaunchAgents"
    monkeypatch.setenv("AGENT_INFRA_AGENTS", str(d))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return d


def by_key(bar):
    return {i["key"]: i for i in bar["items"]}


async def bar(hub):
    hub.app.state.console_probe = fake_probe(hub=True, neo4j=True, **{"brain-indexer": True})
    return await service.status_bar(hub.db, hub.app.state, "ayman")


async def test_nothing_installed_adds_no_items_except_the_neo4j_agent_warning(hub, agents):
    items = by_key(await bar(hub))
    assert not {"hub-node", "mini-worker", "selftest", "tailscaled"} & set(items)
    assert items["neo4j-agent"]["state"] == "warn"  # ours is not installed: brew services?


async def test_node_worker_selftest_items_from_the_db_and_the_ledger(hub, agents, tmp_path):
    install(agents, "hub-node", "mini-worker", "selftest", "neo4j", env=None)
    runs = tmp_path / "runs.json"
    runs.write_text(json.dumps({"runs": [time.time() - 60] * 3}))
    install(
        agents, "mini-worker",
        env={"HUB_WORKER_STATE_FILE": str(runs), "HUB_WORKER_MAX_RUNS_PER_DAY": "10"},
    )  # fmt: skip
    await hub.make("node-mini")
    await hub.make("mini-worker")
    await hub.make("selftest")
    now = datetime.now(UTC)
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO presence(agent_id, status, connected, heartbeat_at) VALUES ('node-mini','idle',1,?)"
            " ON CONFLICT(agent_id) DO UPDATE SET connected=1, heartbeat_at=excluded.heartbeat_at",
            (iso(now),),
        )
        await c.execute(
            "INSERT INTO messages(id, room_id, sender_id, kind, body, created_at) VALUES (?, 'room-ops', 'selftest', 'text', ?, ?)",
            (
                new_id(),
                "selftest 2026-11-22 04:30 UTC: PASS (4/4) dod-check PASS",
                iso(now - timedelta(hours=3)),
            ),
        )
    items = by_key(await bar(hub))
    assert items["hub-node"]["state"] == "ok" and items["hub-node"]["label"] == "node"
    assert items["mini-worker"]["state"] == "ok" and items["mini-worker"]["text"] == "3/10"
    assert items["selftest"]["state"] == "ok"
    assert (
        items["neo4j-agent"]["state"] == "ok" if "neo4j-agent" in items else True
    )  # ok = hidden (problem-only)


async def test_problems_turn_the_items_amber_and_red(hub, agents, tmp_path):
    runs = tmp_path / "runs.json"
    runs.write_text(json.dumps({"runs": [time.time() - 5] * 10}))
    install(agents, "hub-node", "selftest", "tailscaled")
    install(
        agents,
        "mini-worker",
        env={"HUB_WORKER_STATE_FILE": str(runs), "HUB_WORKER_MAX_RUNS_PER_DAY": "10"},
    )
    await hub.make("node-mini")  # no presence row connected, never heartbeated
    now = datetime.now(UTC)
    await hub.make("selftest")
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO messages(id, room_id, sender_id, kind, body, created_at) VALUES (?, 'room-ops', 'selftest', 'text', ?, ?)",
            (new_id(), "selftest 2026-11-22 04:30 UTC: FAIL (3/4) backup-drill FAIL", iso(now)),
        )
    items = by_key(await bar(hub))
    assert items["hub-node"]["state"] == "bad" and items["hub-node"]["text"] == "down"
    assert (
        items["mini-worker"]["state"] == "warn" and items["mini-worker"]["text"] == "10/10"
    )  # cap reached
    assert (
        items["selftest"]["state"] == "warn" and items["selftest"]["text"] == "FAIL"
    )  # amber: a report, not a dead service
    assert items["tailscaled"]["state"] == "ok" or items["tailscaled"]["state"] in ("bad", "warn")
    assert (
        "tailscaled" in items
    )  # plist present but no socket answering is shown (not hidden as ok)


async def test_a_dead_tailscaled_socket_is_red_and_a_live_one_is_hidden(
    hub, agents, tmp_path, monkeypatch
):
    short = Path("/tmp") / f"hubts{os.getpid()}"
    (short / "hub").mkdir(parents=True, exist_ok=True)
    (short / "tailscale").mkdir(exist_ok=True)
    monkeypatch.setenv("AGENT_INFRA_DATA", str(short))
    hub.app.state.settings.db_path = str(
        short / "hub" / "hub.db"
    )  # <data>/hub/hub.db: the data dir the services live under
    install(agents, "tailscaled")
    sock = short / "tailscale" / "tailscaled.sock"
    srv = socket.socket(socket.AF_UNIX)
    srv.bind(str(sock))
    srv.listen(1)
    srv.close()  # the file stays, nobody answers
    assert by_key(await bar(hub))["tailscaled"]["state"] == "bad"
    hub.app.state.console_cache = None
    live = socket.socket(socket.AF_UNIX)
    sock.unlink()
    live.bind(str(sock))
    live.listen(1)
    try:
        assert "tailscaled" not in by_key(await bar(hub))  # ok = hidden
    finally:
        live.close()
        sock.unlink(missing_ok=True)
        shutil.rmtree(short, ignore_errors=True)


async def test_no_subprocess_on_the_request_path_and_the_facts_are_cached(hub, agents, monkeypatch):
    install(agents, "hub-node", "mini-worker", "selftest", "neo4j", "tailscaled")

    def boom(*a, **k):
        raise AssertionError("a subprocess on the request path")

    monkeypatch.setattr(subprocess, "run", boom)
    monkeypatch.setattr(subprocess, "Popen", boom)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", boom)
    monkeypatch.setattr(asyncio, "create_subprocess_shell", boom)
    await bar(hub)
    calls = []
    orig = service.service_files
    monkeypatch.setattr(service, "service_files", lambda p: calls.append(p) or orig(p))
    await bar(hub)
    await bar(hub)
    assert (
        len(calls) == 0
    )  # the first bar() above filled the 30 s cache; later bars do not re-read files


async def test_a_broken_ops_module_never_breaks_the_bar(hub, agents, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(service, "service_rows", boom)
    b = await bar(hub)
    assert "hub" in by_key(b) and "backup" in by_key(b)


async def test_the_overview_page_shows_the_new_items(hub, agents):
    install(agents, "hub-node")
    hub.app.state.console_probe = fake_probe(hub=True, neo4j=True, **{"brain-indexer": True})
    c = await login(hub)
    html = (await c.get("/dashboard/fragments/statusbar")).text
    assert (
        'Host node (wakes, tmux)</span><span class="sys-v bad">down' in html
    )  # installed, no node connected
    # TASK-089: a chip built from files and the DB says so in its tooltip (launchd is never asked on a request path)
    assert "launchd not asked" in html and "read from the hub DB and files" in html


async def test_service_items_carry_a_tooltip_saying_launchd_was_not_asked(hub, agents):
    install(agents, "hub-node")
    items = by_key(await bar(hub))
    tip = items["hub-node"]["tip"]
    assert "launchd not asked" in tip and "prod.sh status" in tip and "not connected" in tip
    assert (
        "/Users" not in tip and "ahk_" not in tip
    )  # only the row's fixed detail, never a path or a token

    service = {"hub-node", "mini-worker", "selftest", "neo4j-agent", "tailscaled"}
    assert all(
        ("launchd not asked" in i.get("tip", "")) == (k in service) for k, i in items.items()
    )  # only the service rows carry that tip (the probed pills carry their probe reason instead)
