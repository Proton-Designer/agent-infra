"""TASK-184: the Register agent drawer. Owner + CSRF, validation, duplicate id, tier ceilings, the token shown once, audit rows."""

from __future__ import annotations

import pytest

from tests.console.test_console import HX, client, fake_probe, login

pytestmark = pytest.mark.asyncio

GOOD = {
    "id": "research-bot",
    "display_name": "Research bot",
    "kind": "claude_code",
    "tier": "local",
    "machine": "mini",
    "purpose": "reads papers",
}


async def owner(hub):
    hub.app.state.console_probe = fake_probe()
    return await login(hub)


async def test_the_register_button_opens_a_drawer_not_the_security_page(hub):
    c = await owner(hub)
    html = (await c.get("/dashboard/agents")).text
    assert (
        'data-drawer="/dashboard/agents/register"' in html
        and "/dashboard/security#connections" not in html
    )
    assert 'id="t-drawer"' in html
    r = await c.get("/dashboard/agents/register", headers=HX)
    assert r.status_code == 200 and "Local agent" in r.text and "Cloud assistant" in r.text
    assert r.headers["cache-control"] == "no-store"


async def test_the_drawer_needs_the_owner(hub):
    anon = client(hub.app)
    for path in (
        "/dashboard/agents/register",
        "/dashboard/agents/register/local",
        "/dashboard/agents/register/cloud",
    ):
        r = await anon.get(path, headers=HX)
        assert r.status_code in (401, 303, 403), path
    r = await anon.post("/dashboard/agents/register", headers=HX, data=GOOD)
    assert r.status_code in (401, 303, 403)
    assert await hub.db.fetchone("SELECT 1 FROM agents WHERE id='research-bot'") is None


async def test_create_needs_the_csrf_header(hub):
    c = await owner(hub)
    r = await c.post("/dashboard/agents/register", data=GOOD)  # no HX-Request
    assert r.status_code == 403
    assert await hub.db.fetchone("SELECT 1 FROM agents WHERE id='research-bot'") is None


async def test_create_shows_the_token_once_and_audits_it(hub):
    c = await owner(hub)
    r = await c.post("/dashboard/agents/register", headers=HX, data=GOOD)
    assert r.status_code == 200 and "is registered" in r.text and "ahk_" in r.text
    token = r.text.split('id="new-token">')[1].split("<")[0]
    assert token.startswith("ahk_")
    assert r.headers["cache-control"] == "no-store"
    assert "claude mcp add" in r.text and "${HUB_TOKEN}" in r.text and "Bearer $HUB_TOKEN" in r.text
    row = await hub.db.fetchone(
        "SELECT kind, trust_tier, machine, display_name, lifecycle FROM agents WHERE id='research-bot'"
    )
    assert (
        row["kind"] == "claude_code"
        and row["trust_tier"] == "local"
        and row["machine"] == "mini"
        and row["lifecycle"] == "permanent"
    )
    assert (
        await hub.client.get("/v1/agents", headers=hub.h(token))
    ).status_code == 200  # the token works
    audits = {
        r["action"]: r
        for r in await hub.db.fetchall(
            "SELECT agent_id, action, target FROM audit_log WHERE target='research-bot'"
        )
    }
    assert audits["console.agent_create"]["agent_id"] == "ayman" and "agent.create" in audits
    # the token is stored only as a hash, and never appears on a later page
    page = (await c.get("/dashboard/agents")).text
    assert token not in page and "research-bot" in page
    assert token not in (await c.get("/dashboard/security")).text
    assert token not in str(await hub.db.fetchall("SELECT detail FROM audit_log"))


async def test_a_second_create_with_the_same_id_is_refused_and_keeps_the_form(hub):
    c = await owner(hub)
    await c.post("/dashboard/agents/register", headers=HX, data=GOOD)
    r = await c.post(
        "/dashboard/agents/register", headers=HX, data={**GOOD, "display_name": "Other"}
    )
    assert (
        r.status_code == 200
        and "already taken" in r.text
        and "ahk_" not in r.text
        and 'value="Other"' in r.text
    )
    assert (await hub.db.fetchone("SELECT COUNT(*) AS n FROM agents WHERE id='research-bot'"))[
        "n"
    ] == 1


@pytest.mark.parametrize(
    "bad",
    [
        {"id": ""},
        {"id": "Has Space"},
        {"id": "-leading"},
        {"id": "x" * 65},
        {"id": "ayman"},
        {"id": "system"},
        {"kind": "human"},
        {"kind": "system"},
        {"tier": "owner"},
        {"tier": "public"},
        {"machine": "bad machine!"},
    ],
)
async def test_validation_refuses_and_creates_nothing(hub, bad):
    c = await owner(hub)
    before = (await hub.db.fetchone("SELECT COUNT(*) AS n FROM agents"))["n"]
    r = await c.post("/dashboard/agents/register", headers=HX, data={**GOOD, **bad})
    assert r.status_code == 200 and 'role="alert"' in r.text and "ahk_" not in r.text
    assert (await hub.db.fetchone("SELECT COUNT(*) AS n FROM agents"))["n"] == before


async def test_scopes_never_include_the_powers_that_are_not_handed_down(hub):
    c = await owner(hub)
    await c.post("/dashboard/agents/register", headers=HX, data=GOOD)
    await c.post(
        "/dashboard/agents/register", headers=HX, data={**GOOD, "id": "ext-bot", "tier": "external"}
    )
    import json

    loc = json.loads(
        (await hub.db.fetchone("SELECT scopes FROM agents WHERE id='research-bot'"))["scopes"]
    )
    ext = json.loads(
        (await hub.db.fetchone("SELECT scopes FROM agents WHERE id='ext-bot'"))["scopes"]
    )
    for forbidden in ("admin", "agents:spawn", "hub:provision", "hub:teams", "auth:introspect"):
        assert forbidden not in loc and forbidden not in ext
    assert "hub:send" in loc and set(ext) <= {"hub:read", "hub:send"}


async def test_untrusted_text_is_escaped_in_the_form_and_the_card(hub):
    c = await owner(hub)
    r = await c.post(
        "/dashboard/agents/register",
        headers=HX,
        data={**GOOD, "id": "Bad<script>", "display_name": "<b>x</b>"},
    )
    assert "<script>" not in r.text and "<b>x</b>" not in r.text
    r = await c.post(
        "/dashboard/agents/register",
        headers=HX,
        data={**GOOD, "display_name": '<img src=x onerror="a(1)">'},
    )
    # the label loses the brackets (TASK-241b) and the template escapes what is left
    assert "<img" not in r.text and 'onerror="a' not in r.text
    assert "img src=x onerror=&#34;a1&#34; (research-bot)" in r.text


async def test_the_cloud_path_shows_the_connector_address_and_pending_requests(hub):
    c = await owner(hub)
    r = await c.get("/dashboard/agents/register/cloud", headers=HX)
    assert r.status_code == 200 and "Cloud assistant" in r.text
    for vendor in ("Claude", "ChatGPT", "Gemini", "Perplexity"):
        assert vendor in r.text or "not configured" in r.text
    assert 'style="' not in r.text
