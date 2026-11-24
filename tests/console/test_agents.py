"""Agents page (TASK-045, CC-3): device grouping, cards, drawer, revoke/rotate (two-step, audited), owner-only + CSRF,
escaping, no secrets, never on the public app."""

from __future__ import annotations

import json
import re

import httpx
import pytest

from tests.console.test_console import HX, client, ct_of, fake_probe, login
from tests.delivery.conftest import add_message
from tests.refused import refused

pytestmark = pytest.mark.asyncio


async def seed(
    hub,
    id,
    *,
    machine="mini",
    tier="local",
    kind=None,
    lifecycle=None,
    status="idle",
    task=None,
    wake=None,
    display=None,
):
    tok = await hub.make(id, tier)
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE agents SET machine=?, display_name=?, wake=? WHERE id=?",
            (machine, display, json.dumps(wake) if wake else None, id),
        )
        if kind:
            await c.execute("UPDATE agents SET kind=? WHERE id=?", (kind, id))
        if lifecycle:
            await c.execute("UPDATE agents SET lifecycle=? WHERE id=?", (lifecycle, id))
        await c.execute(
            "INSERT INTO presence(agent_id, status, task, heartbeat_at, connected) VALUES (?,?,?,strftime('%Y-%m-%dT%H:%M:%fZ','now'),1)"
            " ON CONFLICT(agent_id) DO UPDATE SET status=excluded.status, task=excluded.task, heartbeat_at=excluded.heartbeat_at, connected=1",
            (id, status, task),
        )
    return tok


async def agents_page(hub):
    hub.app.state.console_probe = fake_probe()
    return await login(hub)


async def test_devices_cards_and_the_hub_node_card(hub):
    await seed(
        hub,
        "w1",
        kind="sdk_worker",
        status="busy",
        task="TASK-9 <img src=x onerror=alert(1)>",
        display="Worker <b>One</b>",
    )
    await seed(hub, "node-mini", kind="sdk_worker")
    await seed(hub, "cc-mini-a", kind="claude_code", lifecycle="session")
    await seed(hub, "mb1", machine="macbook", kind="claude_code")
    await seed(hub, "cloud1", machine="", tier="public", kind="chatgpt")
    await seed(hub, "spectre", machine="", tier="external", kind="spectre")
    c = await agents_page(hub)
    r = await c.get("/dashboard/agents")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    html = r.text
    for dev in ("Mac Mini", "MacBook", "Cloud"):
        assert f"{dev} <span" in html, dev
    assert "External <span" not in html  # Spectre and the vendor apps are all under Cloud
    assert re.search(r"hub-node idle", html) and "1/1 sessions online" in html  # the device card
    assert (
        "busy" in html
        and "TASK-9 &lt;img src=x onerror=alert(1)&gt;" in html
        and "Worker &lt;b&gt;One&lt;/b&gt;" in html
    )
    assert "<img src=x" not in html and "<b>One" not in html  # untrusted text is escaped
    assert 'href="/dashboard/agents"' in html and 'class="on"' in html  # nav marks the Agents page
    assert "viewport" in html and "agents.css" in html
    # cloud devices (vendor apps and Spectre) are derived, never read from a machine column
    i = html.index("Cloud <span")
    assert "cloud1" in html[i:] and "spectre" in html[i:]
    assert 'style="' not in html  # CSP is default-src 'self': inline styles would be blocked


async def test_card_fields_wake_channels_token_and_linked_task(hub):
    await seed(
        hub,
        "w1",
        kind="sdk_worker",
        wake={
            "type": "http",
            "url": "https://hooks.example/secret-path-123",
            "secret_item": "agent-hub-ntfy",
        },
    )
    tid, _ = await add_message(hub, "w1", body="Write the report", kind="task", task=True)
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE tasks SET state='working', assignee_id='w1' WHERE message_id=?", (tid,)
        )
        await c.execute(
            "INSERT INTO wake_log(id, agent_id, type, reason, at, ok, error) VALUES ('wl1','w1','http','mention', strftime('%Y-%m-%dT%H:%M:%fZ','now'), 0, 'timeout')"
        )
        await c.execute(
            "UPDATE tokens SET last_used_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE agent_id='w1'"
        )
    html = (await (await agents_page(hub)).get("/dashboard/agents")).text
    assert "wake: http · last FAILED" in html  # type and last result only
    assert (
        "hooks.example" not in html and "secret-path" not in html and "agent-hub-ntfy" not in html
    )  # never the wake target
    assert "hub task (working): Write the report" in html
    assert "#general" in html  # channels it is in
    assert re.search(
        r"token \d+ [smhd] old · used \d+ [smhd] ago · expires in \d+ d", html
    )  # relative, never raw ISO
    assert not re.search(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}",
        html.split('<aside id="drawer"')[0].split("agent-groups")[1],
    )  # no raw timestamps on cards


async def test_no_secrets_on_the_agents_pages(hub):
    tok = await seed(hub, "w1", kind="sdk_worker")
    c = await agents_page(hub)
    blob = (
        (await c.get("/dashboard/agents")).text
        + (await c.get("/dashboard/fragments/agent-cards")).text
        + (await c.get("/dashboard/agents/w1/drawer")).text
    )
    for bad in (hub.admin, tok, "ahk_", "token_hash", "sha256", "Bearer ", "scopes"):
        assert bad not in blob, bad
    hashes = {r["hash"] for r in await hub.db.fetchall("SELECT hash FROM tokens")}
    assert not any(h in blob for h in hashes) and not re.search(r"\b[0-9a-f]{64}\b", blob)


async def test_the_drawer_shows_escaped_traffic_wake_log_and_audit(hub):
    await seed(hub, "w1", kind="sdk_worker")
    await add_message(hub, "w1", body="hello <script>alert(1)</script> world")
    await add_message(
        hub, "ayman", room="room-general", body="@w1 look <i>here</i>", mentions=["w1"]
    )
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO wake_log(id, agent_id, type, reason, at, ok) VALUES ('wl1','w1','channel','dm', strftime('%Y-%m-%dT%H:%M:%fZ','now'), 1)"
        )
    c = await agents_page(hub)
    d = await c.get("/dashboard/agents/w1/drawer")
    assert d.status_code == 200
    t = d.text
    assert "hello &lt;script&gt;alert(1)&lt;/script&gt; world" in t and "<script>alert(1)" not in t
    assert "look &lt;i&gt;here&lt;/i&gt;" in t and "channel" in t and "ok" in t
    assert "Rotate token" in t and "Revoke agent" in t
    assert await hub.db.fetchone(
        "SELECT 1 FROM audit_log WHERE action='console.agent_view' AND target='w1'"
    )
    assert (await c.get("/dashboard/agents/nobody/drawer")).status_code == 404
    assert (await c.get("/dashboard/agents/..%2Fx/drawer")).status_code in (404, 422)


async def test_revoke_is_two_step_enforced_by_the_server_and_audited(hub):
    tok = await seed(hub, "w1", kind="sdk_worker")
    await seed(hub, "w1-child", kind="subagent")
    async with hub.db.write() as c:
        await c.execute("UPDATE agents SET parent_id='w1' WHERE id='w1-child'")
    c = await agents_page(hub)
    r = await c.post("/dashboard/agents/w1/revoke", headers=HX)  # step one: only a confirm panel
    assert (
        r.status_code == 200 and "Revoke w1?" in r.text and 'name="confirm" value="yes"' in r.text
    )
    ct = ct_of(r.text)
    r = await c.post("/dashboard/agents/w1/revoke", headers=HX, data={"confirm": "no"})
    assert "Revoke w1?" in r.text
    assert (
        await hub.client.get("/v1/agents", headers=hub.h(tok))
    ).status_code == 200  # still alive
    r = await c.post("/dashboard/agents/w1/revoke", headers=HX, data={"confirm": "yes", "ct": ct})
    assert r.status_code == 200 and "w1 revoked" in r.text and "2 identities" in r.text
    assert (
        await hub.client.get("/v1/agents", headers=hub.h(tok))
    ).status_code == 401  # the token is dead
    row = await hub.db.fetchone(
        "SELECT agent_id, target FROM audit_log WHERE action='agent.revoke'"
    )
    assert row["agent_id"] == "ayman" and row["target"] == "w1"
    assert (
        await c.post("/dashboard/agents/w1/revoke", headers=HX, data={"confirm": "yes"})
    ).status_code == 404  # gone


async def test_rotate_shows_the_new_token_once_and_kills_the_old_one(hub):
    old = await seed(hub, "w1", kind="sdk_worker")
    c = await agents_page(hub)
    r = await c.post("/dashboard/agents/w1/rotate", headers=HX)
    assert "Rotate the token of w1?" in r.text and "new-token" not in r.text
    ct = ct_of(r.text)
    assert (
        await hub.client.get("/v1/agents", headers=hub.h(old))
    ).status_code == 200  # nothing changed yet
    r = await c.post("/dashboard/agents/w1/rotate", headers=HX, data={"confirm": "yes", "ct": ct})
    m = re.search(r'id="new-token">([^<]+)<', r.text)
    assert m is not None
    new = m.group(1)
    assert new != old and r.headers["cache-control"] == "no-store" and "shown ONCE" in r.text
    assert (await hub.client.get("/v1/agents", headers=hub.h(old))).status_code == 401
    assert (await hub.client.get("/v1/agents", headers=hub.h(new))).status_code == 200
    for page in (
        "/dashboard/agents",
        "/dashboard/fragments/agent-cards",
        "/dashboard/agents/w1/drawer",
    ):
        assert new not in (await c.get(page)).text  # never again
    assert await hub.db.fetchone(
        "SELECT 1 FROM audit_log WHERE action='token.rotate' AND target='w1' AND agent_id='ayman'"
    )
    assert new not in json.dumps(
        [dict(x) for x in await hub.db.fetchall("SELECT * FROM audit_log")]
    )  # not in the audit either


async def test_the_owner_and_system_identities_cannot_be_revoked_or_rotated_here(hub):
    c = await agents_page(hub)
    for who in ("ayman", "system"):
        for action in ("revoke", "rotate"):
            r = await c.post(
                f"/dashboard/agents/{who}/{action}", headers=HX, data={"confirm": "yes"}
            )
            assert r.status_code == 403, (who, action)
    assert (
        await c.get("/dashboard/agents")
    ).status_code == 200  # the cookie still works: ayman's token was not touched
    assert "hub token rotate" in (await c.get("/dashboard/agents/ayman/drawer")).text


async def test_every_route_is_owner_only_and_posts_are_csrf_protected(hub):
    tok = await seed(hub, "w1", kind="sdk_worker")
    anon = client(hub.app)
    nonowner = client(hub.app, cookies={"hub_session": tok})
    assert (await anon.get("/dashboard/agents")).status_code == 303
    assert (await nonowner.get("/dashboard/agents")).status_code == 403
    gets = ("/dashboard/fragments/agent-cards", "/dashboard/agents/w1/drawer")
    posts = ("/dashboard/agents/w1/revoke", "/dashboard/agents/w1/rotate")
    for p in gets:
        assert (await anon.get(p)).status_code == 401 and (
            await nonowner.get(p)
        ).status_code == 403, p
    for p in posts:
        assert (await anon.post(p, headers=HX, data={"confirm": "yes"})).status_code == 401, p
        assert (await nonowner.post(p, headers=HX, data={"confirm": "yes"})).status_code == 403, p
    c = await agents_page(hub)
    for p in posts:
        assert (await c.post(p, data={"confirm": "yes"})).status_code == 403, (
            p
        )  # no HX-Request header
        r = await c.post(
            p, headers={**HX, "Origin": "http://evil.example"}, data={"confirm": "yes"}
        )
        assert r.status_code == 403, p
    assert (
        await hub.client.get("/v1/agents", headers=hub.h(tok))
    ).status_code == 200  # nothing happened to w1


async def test_no_agents_route_exists_on_the_public_app(tmp_path):
    from hub.app import create_app
    from hub.config import Settings
    from hub.public.app import create_public_app

    origin = "https://hub.example.com"
    st = Settings(db_path=str(tmp_path / "p.db"), reaper_interval_s=0, public_enabled=True, public_allow_loopback=True, public_port=0, public_base_url=origin)  # fmt: skip
    app = create_app(st)
    async with app.router.lifespan_context(app):
        pub = create_public_app(app, st, app.state.public_mcp)
        from hub.console.agents_router import router as mine_router

        mine = sorted({r.path for r in mine_router.routes})  # type: ignore[attr-defined]
        assert len(mine) >= 4  # the scan really finds the new routes on the private app
        assert {
            type(getattr(r, "endpoint", None)).__name__
            for r in pub.routes
            if getattr(r, "path", "").startswith("/dashboard")
        } <= {"ConsolePassthrough"}
        c = httpx.AsyncClient(transport=httpx.ASGITransport(app=pub), base_url=origin)
        for p in [x.replace("{agent_id}", "w1") for x in mine] + [
            "/dashboard/static/agents.css",
            "/dashboard/static/agents.js",
        ]:
            for m in ("GET", "POST"):
                r = await c.request(m, p, headers=HX)
                assert refused(r) or (
                    p.startswith("/dashboard/static/") and r.status_code == 200
                ), (m, p)
                assert (await c.request(m, p, headers=HX)).status_code != 401


async def test_sessions_are_collapsed_and_plumbing_is_marked(hub):
    await seed(hub, "brain-svc", kind="sdk_worker")
    for i in range(3):
        await seed(
            hub,
            f"cc-mini-s{i}",
            kind="claude_code",
            lifecycle="session",
            status="offline" if i else "busy",
        )
    html = (await (await agents_page(hub)).get("/dashboard/agents")).text
    assert "<summary>3 sessions</summary>" in html and "1/3 sessions online" in html
    # background services are not on the Agents page (no Message/Ping): they are listed on Security
    assert "agent-card plumbing" not in html and "brain-svc" not in html
    sec = (await (await agents_page(hub)).get("/dashboard/security")).text
    assert 'id="services"' in sec and "brain-svc" in sec and "Brain search server" in sec


async def test_channel_agent_reads_push_channel_and_seen_follows_token_use(hub):
    """TASK-166: an agent kept online by its inbox long-poll (hub_channel) shows 'push (channel)', not 'wake: none';
    an agent with no heartbeat at all still shows when its token was last used."""
    tok = await hub.make("chan-1", "local")
    await hub.client.get("/v1/inbox", headers=hub.h(tok), params={"wait": 0.05})
    await hub.make("quiet-1", "local")  # never polled: offline, no heartbeat
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE tokens SET last_used_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE agent_id='quiet-1'"
        )
    html = (await (await agents_page(hub)).get("/dashboard/agents")).text
    chan = html[html.index("chan-1") :]
    assert (
        "wake: push (channel)" in chan.split("quiet-1")[0]
        and "wake: none" not in chan.split("quiet-1")[0]
    )
    quiet = html[html.index("quiet-1") :]
    assert (
        "seen never" not in quiet.split("wake:")[0]
    )  # the token use counts as a sign of life for "seen"
