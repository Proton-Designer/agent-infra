"""Agents page (TASK-045, CC-3): device grouping, cards, drawer, revoke/rotate (two-step, audited), owner-only + CSRF,
escaping, no secrets, never on the public app."""

from __future__ import annotations

import json
import re
from pathlib import Path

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


def card_of(html: str, name_start: str) -> str:
    return "<article" + html.split(f'data-name="{name_start}')[1].split("</article>")[0]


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
    assert (
        re.search(r"hub-node idle", html) and "(1 session) ·" in html
    )  # the device card: one count
    assert (
        "busy" in html
        and "TASK-9 &lt;img src=x onerror=alert(1)&gt;" in html
        and "Worker bOne/b"
        in html  # a name loses its brackets (TASK-241b: nothing may pass for the id)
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
    c = await agents_page(hub)
    html = (await c.get("/dashboard/agents")).text
    card = card_of(html, "w1")
    pop = (await c.get("/dashboard/agents/w1/drawer")).text
    assert "Write the report" in card  # the one line of what it is doing
    for absent in (
        "Mode:",
        "#general",
        "Verification",
        "Expires",
        "data-copy",
        "sdk_worker<",
        "permanent",
    ):
        assert absent not in card.split(">", 1)[1], absent  # everything else is in the popup
    assert (
        re.findall(r"<button[^>]*>([^<]+)</button>", card) == ["Ping", "Details"]
        and ">Message</a>" in card
    )
    assert (
        'id="ad-w1"' in card and "never ago" not in html + pop
    )  # the id lets htmx keep focus across the 5 s refresh
    assert "Mode: http" in pop and "FAILED" in pop and "timeout" in pop
    assert (
        "hooks.example" not in pop + html
        and "secret-path" not in pop + html
        and "agent-hub-ntfy" not in pop + html
    )
    assert "Write the report" in pop and "(working)" in pop
    assert "#general" in pop and ">Rooms<" in pop
    assert re.search(r"<dt>Age</dt><dd>\d+ [smhd]", pop) and re.search(
        r"<dt>Expires</dt><dd>in \d+ d", pop
    )
    assert not re.search(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", html.split("agent-groups")[1].split("<script")[0]
    )
    assert (
        'href="/dashboard/dm/w1"' in pop and "Open team" not in pop and ">Team<" not in pop
    )  # only what is present
    # nothing twice
    for once in (
        "Mode: http",
        "<h4>Rooms</h4>",
        "<h4>Token</h4>",
        "<h4>Identity</h4>",
        "<h4>Status</h4>",
        "data-copy=",
    ):
        assert pop.count(once) == 1, once
    assert pop.split("<h4>Rooms</h4>")[1].split("</section>")[0].count("#general") == 1


async def test_the_popup_names_the_team_role_boss_and_model_and_the_card_shows_name_and_team(hub):
    await seed(hub, "boss-1", display="Lead (Blue <Team>)")
    await seed(hub, "eng-1", display="Engineer 1 (Blue <Team>)")
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO teams(id, name, host, status, created_at, updated_at) VALUES ('blue','Blue <Team>','mini','running','2026-11-26T00:00:00Z','2026-11-26T00:00:00Z')"
        )
        await c.execute(
            "INSERT INTO team_members(team_id, agent_id, role_title, parent_agent_id, model, added_at) VALUES ('blue','eng-1','Builder <i>','boss-1','sonnet','2026-11-26T00:00:00Z')"
        )
    c = await agents_page(hub)
    card = card_of((await c.get("/dashboard/agents")).text, "engineer 1")
    assert "<b>Lead</b>" in card_of((await c.get("/dashboard/agents")).text, "lead")
    assert (
        "<b>Engineer 1</b>" in card
        and "· Blue &lt;Team&gt;</span>" in card
        and "<Team>" not in card
    )
    pop = (await c.get("/dashboard/agents/eng-1/drawer")).text
    assert (
        "<dt>Role</dt><dd>Builder &lt;i&gt;</dd>" in pop
        and "<dt>Reports to</dt><dd>Lead Blue Team (boss-1)</dd>"
        in pop  # TASK-241b: name + verified id
    )
    assert (
        "<dt>Model</dt><dd>sonnet</dd>" in pop
        and 'href="/dashboard/agents/teams/blue"' in pop
        and "<i>" not in pop
    )


async def test_cards_have_the_same_lines_with_and_without_a_task_or_context(hub):
    await seed(hub, "busy-1", kind="claude_code", status="busy", task="x" * 300 + "<img>")
    await seed(hub, "quiet-2", kind="sdk_worker")
    html = (await (await agents_page(hub)).get("/dashboard/agents")).text
    a, b = card_of(html, "busy-1"), card_of(html, "quiet-2")
    assert a.count("ac-line") == b.count("ac-line") == 3
    assert (
        "ac-text" not in b.split("ac-task")[1].split("</div>")[0]
    )  # no task: an empty line, no filler text
    assert 'title="' + "x" * 300 in a and "<img>" not in a
    css = (Path(__file__).resolve().parents[2] / "hub/dashboard/static/agents.css").read_text()  # noqa: ASYNC240
    assert ".agent-card .card-actions { margin-top:auto" in css and "text-overflow:ellipsis" in css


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


async def test_a_row_saying_why_no_wake_is_not_shown_as_a_failed_wake(hub):
    await seed(hub, "w1", kind="sdk_worker")
    async with hub.app.state.db.write() as w:
        await w.execute(
            "INSERT INTO wake_log(id, agent_id, type, reason, at, ok, error) VALUES"
            " ('wl9','w1','suppressed','held: its quiet hours; wakes when they end', strftime('%Y-%m-%dT%H:%M:%fZ','now'), 0, 'quiet_hours')"
        )
    c = await agents_page(hub)
    pop = (await c.get("/dashboard/agents/w1/drawer")).text
    assert "held: its quiet hours; wakes when they end" in pop and "FAILED" not in pop
    page = (await c.get("/dashboard/agents")).text
    assert "quiet_hours" not in page  # the card's "last wake" is about attempts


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


@pytest.mark.guard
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
    assert (
        "<summary>3 sessions</summary>" in html
        and "3 agents (3 sessions) · 1 online · 1 busy" in html
    )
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
    c = await agents_page(hub)
    assert "Mode: push (channel)" in (await c.get("/dashboard/agents/chan-1/drawer")).text
    assert "Mode: none" in (await c.get("/dashboard/agents/quiet-1/drawer")).text
    assert "seen never" not in card_of(
        html, "quiet-1"
    )  # the token use counts as a sign of life for "seen"


async def test_a_connectors_card_says_which_tool_list_its_app_has_and_how_to_refresh_it(hub):
    """Shown on his page only: nothing is posted or pushed."""
    from hub.mcp import tool_lists

    await seed(hub, "gpt", tier="public", kind="chatgpt", lifecycle="permanent")
    await seed(hub, "w1", kind="sdk_worker")
    names = (await hub.app.state.mcp.offer("chatgpt", "public")).names
    had = [n for n in names if n not in ("get_attachment", "get_message")]
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO hub_state(key, value, updated_at) VALUES (?,?,'2026-11-24T12:00:00.000Z')",
            (tool_lists.LIST + "gpt", json.dumps({"hash": "old", "names": had})),
        )
    c = await agents_page(hub)
    before = await hub.db.fetchone("SELECT COUNT(*) AS n FROM messages")
    line = f"{len(had)} of {len(names)} tools: refresh the connector in ChatGPT"
    for url in ("/dashboard/agents", "/dashboard/fragments/agent-cards"):
        html = (await c.get(url)).text
        assert "old tool list" in card_of(html, "gpt") and line in card_of(html, "gpt"), url
        assert "old tool list" not in card_of(html, "w1")
    pop = (await c.get("/dashboard/agents/gpt/drawer")).text
    assert "tool list from Nov 24" in pop and line in pop and "chatgpt.com/plugins" in pop
    assert "drawer-tool-list" not in (await c.get("/dashboard/agents/w1/drawer")).text
    after = await hub.db.fetchone("SELECT COUNT(*) AS n FROM messages")
    assert after["n"] == before["n"]
