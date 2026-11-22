"""Setup checklist (TASK-057): statuses from fixtures, the needs-you line, no secrets, owner-only, never on the public app."""

from __future__ import annotations

import json
import re
import time
from datetime import UTC, datetime, timedelta

from hub.console import setup
from hub.db.util import new_id
from tests.console.test_console import HX, client, login
from tests.delivery.conftest import hub  # noqa: F401  (fixture)


def iso(days: float = 0.0) -> str:
    return (
        (datetime.now(UTC) - timedelta(days=days))
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


async def agent(h, id, kind, *, machine=None, used_days=None, revoked=False, lifecycle="permanent"):
    async with h.db.write() as c:
        await c.execute(
            "INSERT INTO agents(id, kind, lifecycle, trust_tier, scopes, machine, created_at, revoked_at)"
            " VALUES (?,?,?,?,'[]',?,?,?)",
            (
                id,
                kind,
                lifecycle,
                "public",
                machine,
                iso(30 if lifecycle == "permanent" else 0.1),
                iso(1) if revoked else None,
            ),
        )
        if used_days is not None:
            await c.execute(
                "INSERT INTO tokens(id, agent_id, hash, created_at, last_used_at) VALUES (?,?,?,?,?)",
                (new_id(), id, new_id().ljust(64, "0"), iso(30), iso(used_days)),
            )


def probe(ssh="off", vnc="off", sshd=0):
    return lambda: {"ssh": ssh, "vnc": vnc, "sshd": sshd}


async def view(hub, **kw):  # noqa: F811
    hub.app.state.setup_probe = kw.get("probe") or probe()
    hub.app.state._state.pop("setup_left_cache", None)
    hub.app.state._state.pop("console_cache", None)
    return await setup.setup_view(hub.db, hub.app.state)


def by(v):
    return {i["key"]: i for s in v["sections"] for i in s["items"]}


async def test_an_empty_hub_has_every_counted_step_to_do(hub):  # noqa: F811
    v = by(await view(hub))
    assert [k for k, i in v.items() if i["counted"] and i["state"] == "todo"] == [
        "claude-ai", "macbook-node", "macbook-cc", "ntfy",
    ]  # fmt: skip
    assert (await view(hub))["left"] == 4
    assert v["chatgpt"]["state"] == "optional" and v["chatgpt"]["counted"] is False
    assert (
        "public endpoint" in v["claude-ai"]["summary"]
    )  # not configured: says so instead of a URL


async def test_statuses_follow_live_data(hub):  # noqa: F811
    await agent(hub, "claude-web", "claude_app", used_days=1)  # seen yesterday: onboarded
    await agent(hub, "gpt", "chatgpt", used_days=10)  # last seen 10 days ago: not yet
    await agent(hub, "gem", "gemini", used_days=1, revoked=True)  # revoked: not yet
    await agent(hub, "node-macbook", "sdk_worker", machine="macbook", used_days=0.1)
    await agent(
        hub, "node-mini", "sdk_worker", machine="mini", used_days=0.1
    )  # wrong machine: no help
    await agent(
        hub,
        "cc-macbook-x-1a2b",
        "claude_code",
        machine="macbook",
        lifecycle="session",
        used_days=None,
    )
    v = by(await view(hub))
    assert v["claude-ai"]["state"] == "done" and "last seen" in v["claude-ai"]["summary"]
    assert v["chatgpt"]["state"] == "optional" and v["gemini"]["state"] == "optional"
    assert v["macbook-node"]["state"] == "done" and v["macbook-cc"]["state"] == "done"
    assert (await view(hub))["left"] == 1  # only ntfy is left
    # positive control: the same MacBook agent on another machine does not count
    async with hub.db.write() as c:
        await c.execute("UPDATE agents SET machine='mini' WHERE id='node-macbook'")
    assert by(await view(hub))["macbook-node"]["state"] == "todo"


async def test_a_stale_agent_is_not_onboarded(hub):  # noqa: F811
    await agent(hub, "claude-web", "claude_app", used_days=8)
    assert by(await view(hub))["claude-ai"]["state"] == "todo"
    async with hub.db.write() as c:
        await c.execute("UPDATE tokens SET last_used_at=? WHERE agent_id='claude-web'", (iso(6.5),))
    assert by(await view(hub))["claude-ai"]["state"] == "done"


async def test_connector_steps_use_the_public_url_and_the_oauth_state(hub):  # noqa: F811
    s = hub.app.state.settings
    hub.app.state.settings = s.model_copy(
        update={
            "public_enabled": True,
            "public_base_url": "https://mini.example.ts.net/",
            "public_oauth_enabled": True,
        }
    )
    item = by(await view(hub))["claude-ai"]
    assert (
        item["commands"] == ["https://mini.example.ts.net/mcp"]
        and item["href"] == "/dashboard/security"
    )
    assert any("Security page" in x for x in item["steps"]) and item["runbook"].endswith(
        "phase4-public-endpoint.md"
    )
    hub.app.state.settings = s.model_copy(
        update={
            "public_enabled": True,
            "public_base_url": "https://mini.example.ts.net",
            "public_oauth_enabled": False,
        }
    )
    assert any("OAuth server is off" in x for x in by(await view(hub))["claude-ai"]["steps"])
    hub.app.state.settings = s.model_copy(
        update={"public_enabled": True, "public_base_url": "http://plain.example"}
    )
    assert by(await view(hub))["claude-ai"]["commands"] == []  # only an https origin is offered


async def test_ntfy_status_never_exposes_the_topic_or_the_token_item(hub):  # noqa: F811
    secret, item = "SECRETTOPIC-9f8e7d", "agent-hub-ntfy-ITEM"
    wake = {
        "type": "ntfy",
        "target": {"url": f"https://ntfy.sh/{secret}", "token_item": item},
        "min_interval_s": 60,
    }
    async with hub.db.write() as c:
        await c.execute("UPDATE agents SET wake=? WHERE id='ayman'", (json.dumps(wake),))
    hub.app.state.setup_probe = probe()
    c = await login(hub)
    r = await c.get("/dashboard/setup")
    assert (
        r.status_code == 200 and "Phone alerts" in r.text and "wake configured" in r.text
    )  # it was read
    for forbidden in (secret, item, "ntfy.sh/", hub.admin):
        assert (
            forbidden not in r.text
            and forbidden not in (await c.get("/dashboard/fragments/setup", headers=HX)).text
        )
    assert (
        not re.search(r"\b[0-9a-f]{64}\b", r.text)
        and "ahk_" not in r.text
        and 'style="' not in r.text
    )
    async with hub.db.write() as cx:
        await cx.execute("UPDATE agents SET wake=NULL WHERE id='ayman'")
    assert by(await view(hub))["ntfy"]["state"] == "todo"


async def test_remote_login_from_the_cached_probe(hub):  # noqa: F811
    v = by(await view(hub, probe=probe(ssh="on", vnc="off", sshd=1)))
    assert v["ssh"]["state"] == "done" and v["vnc"]["state"] == "optional"
    assert v["sshd"]["state"] == "todo" and "PasswordAuthentication no" in v["sshd"]["summary"]
    assert v["sshd"]["counted"] is False  # optional: never part of "steps left"
    assert by(await view(hub, probe=probe(ssh="on", sshd=0)))["sshd"]["state"] == "done"
    assert by(await view(hub, probe=probe(ssh="on", sshd=2)))["sshd"]["state"] == "unknown"
    assert "sshd" not in by(
        await view(hub, probe=probe(ssh="off", sshd=1))
    )  # no forward, nothing to warn about

    def boom():
        raise RuntimeError("tailscale hung")

    v = by(await view(hub, probe=boom))
    assert (
        v["ssh"]["state"] == "unknown" and v["vnc"]["state"] == "unknown"
    )  # a broken probe never breaks the page


async def test_the_probe_is_cached(hub):  # noqa: F811
    calls = []

    def counting():
        calls.append(1)
        return {"ssh": "on", "vnc": "on", "sshd": 0}

    hub.app.state.setup_probe = counting
    hub.app.state._state.pop("console_cache", None)
    await setup.setup_view(hub.db, hub.app.state)
    await setup.setup_view(hub.db, hub.app.state)
    assert len(calls) == 1


async def test_needs_you_gets_one_setup_line_and_drops_it_when_done(hub):  # noqa: F811
    hub.app.state.setup_probe = probe()
    c = await login(hub)
    r = await c.get("/dashboard/fragments/needs", headers=HX)
    assert r.text.count("Setup: 4 steps left") == 1 and "/dashboard/setup" in r.text
    await agent(hub, "claude-web", "claude_app", used_days=1)
    hub.app.state._state.pop("setup_left_cache", None)
    assert "Setup: 3 steps left" in (await c.get("/dashboard/fragments/needs", headers=HX)).text
    hub.app.state.setup_left_cache = (time.monotonic(), 0)
    assert "Setup:" not in (await c.get("/dashboard/fragments/needs", headers=HX)).text


async def test_setup_is_owner_only_read_only_and_linked_from_the_nav(hub):  # noqa: F811
    tok = await hub.make("w1")
    anon, other = client(hub.app), client(hub.app, cookies={"hub_session": tok})
    assert (await anon.get("/dashboard/setup")).status_code == 303
    assert (await other.get("/dashboard/setup")).status_code == 403
    assert (await anon.get("/dashboard/fragments/setup")).status_code == 401
    assert (await other.get("/dashboard/fragments/setup")).status_code == 403
    hub.app.state.setup_probe = probe()
    owner = await login(hub)
    page = (await owner.get("/dashboard/setup")).text
    assert 'href="/dashboard/setup"' in page and "Connect your apps" in page
    rows = await hub.db.fetchall(
        "SELECT action, target FROM audit_log WHERE action='dashboard.view'"
    )
    assert ("dashboard.view", "setup") in [(r["action"], r["target"]) for r in rows]
    for method in ("post", "put", "delete"):
        assert (await getattr(owner, method)("/dashboard/setup", headers=HX)).status_code in (
            404,
            405,
        )
