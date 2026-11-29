"""Control Center shell + Overview (TASK-044): status bar, needs-you, no secrets, owner-only, never on the public app."""

from __future__ import annotations

import hashlib
import re
import time

import httpx
import pytest

from hub.console import home, needs_card, service
from hub.dashboard import auth
from tests.delivery.conftest import add_message

pytestmark = pytest.mark.asyncio

HX = {"HX-Request": "true"}


def client(app, **kw) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 5555)),
        base_url="http://test",
        **kw,
    )


async def login(hub) -> httpx.AsyncClient:
    c = client(hub.app)
    r = await c.post("/dashboard/login", data={"token": hub.admin})
    assert r.status_code == 303
    return c


def fake_probe(**ok):
    def probe():
        return {k: (v, "x") for k, v in ok.items()}

    return probe


async def test_overview_renders_the_shell_and_the_status_bar(hub):
    hub.app.state.console_probe = fake_probe(hub=True, neo4j=True, **{"brain-indexer": True})
    c = await login(hub)
    r = await c.get("/dashboard/activity")
    assert r.status_code == 200 and "default-src 'self'" in r.headers["content-security-policy"]
    html = r.text
    for want in (
        "AGENT HUB",
        "Activity",
        "Agents",
        "Work",
        "Chat",
        "Brain graph",
        "Brain indexer",
        "Last backup",
        "Online now",
        "Needs you",
        "os.css",
    ):
        assert want in html, want
    assert 'class="sys-sum' in html and "sys-v ok" in html  # graph/indexer ok
    assert (
        "Setup: " in html and "/dashboard/setup" in html
    )  # TASK-057: nothing is set up in an empty hub
    hub.app.state.setup_left_cache = (
        time.monotonic(),
        0,
    )  # nothing left to set up: the empty state returns
    assert "Nothing needs you" in (await c.get("/dashboard/activity")).text
    assert "Pause all sends" not in html and 'id="pause"' not in html  # only Security pauses
    assert (await c.get("/dashboard/classic")).status_code == 200  # the old page keeps working


async def test_status_bar_colours_follow_the_probes_and_pause(hub):
    hub.app.state.console_probe = fake_probe(neo4j=False, **{"brain-indexer": True})
    c = await login(hub)
    bar = (await c.get("/dashboard/fragments/statusbar")).text
    assert re.search(r'Brain graph</span><span class="sys-v bad">down', bar)
    assert re.search(r'Brain indexer \(Drive sync\)</span><span class="sys-v ok">OK', bar)
    assert (
        "Brain graph" in bar.split("NEEDS A LOOK")[1].split("CORE SERVICES")[0]
    )  # a problem is listed first, in plain words
    await c.post("/dashboard/pause", headers=HX)
    bar = (await c.get("/dashboard/fragments/statusbar")).text
    assert 'sys-v warn">paused' in bar
    assert "Resume sends" not in (await c.get("/dashboard")).text
    assert "Resume sends" in (await c.get("/dashboard/security")).text  # the only control
    # a paused hub is also a needs-you item
    assert "The hub is paused" in (await c.get("/dashboard/fragments/needs")).text


async def test_needs_you_lists_ops_alerts_tasks_and_dms_and_ack_clears_an_alert(hub):
    hub.app.state.console_probe = fake_probe()
    await hub.make("w1")
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO messages(id, room_id, sender_id, kind, body, created_at) VALUES"
            " ('01OPSALERT0000000000000001','room-ops','system','system','Public exposure check FAILED: fix it', strftime('%Y-%m-%dT%H:%M:%fZ','now'))"
        )
    # a task HE posted that waits for input: one that only agents wait on is not counted (NEEDS-YOU)
    tid, _ = await add_message(hub, "ayman", body="Book <b>dentist</b>", kind="task", task=True)
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE tasks SET state='input_required', assignee_id='w1' WHERE message_id=?", (tid,)
        )
    cl = await login(hub)
    frag = (await cl.get("/dashboard/fragments/needs")).text
    assert "Public exposure check FAILED" in frag and "waiting for input (w1)" in frag
    assert "&lt;b&gt;dentist" in frag and "<b>dentist" not in frag  # peer text is escaped
    bar = (await cl.get("/dashboard/fragments/statusbar")).text
    assert (
        'class="needs' not in bar
    )  # TASK-178: the red flag is gone; Home's badge counts the Needs-you list
    assert 'title="needs you">' in (await cl.get("/dashboard")).text
    # ack needs CSRF + the owner; then the alert is gone but the task stays
    assert (
        await cl.post("/dashboard/ack", data={"kind": "ops_alert", "ref": OPS})
    ).status_code == 403
    r = await cl.post(
        "/dashboard/ack",
        data={"kind": "ops_alert", "ref": OPS},
        headers=HX,
    )
    assert (
        r.status_code == 200
        and "Public exposure check FAILED" not in r.text
        and "waiting for input" in r.text
    )
    assert "console.ack" in [
        x["action"] for x in await hub.db.fetchall("SELECT action FROM audit_log")
    ]


async def test_everything_is_owner_only_and_unauthenticated_redirects(hub):
    tok = await hub.make("w1")
    anon = client(hub.app)
    assert (await anon.get("/dashboard")).status_code == 303
    for path in (
        "/dashboard/fragments/statusbar",
        "/dashboard/fragments/needs",
        "/dashboard/fragments/online",
    ):
        assert (await anon.get(path)).status_code == 401, path
        assert (await client(hub.app, cookies={"hub_session": tok}).get(path)).status_code == 403, (
            path
        )
    assert (
        await anon.post("/dashboard/ack", data={"kind": "k", "ref": "r"}, headers=HX)
    ).status_code == 401
    assert (
        await client(hub.app, cookies={"hub_session": tok}).post(
            "/dashboard/ack", data={"kind": "k", "ref": "r"}, headers=HX
        )
    ).status_code == 403
    assert (
        await client(hub.app, cookies={"hub_session": tok}).get("/dashboard")
    ).status_code == 403


async def test_no_secrets_on_any_console_page(hub):
    hub.app.state.console_probe = fake_probe(hub=True)
    await hub.make("w1")
    c = await login(hub)
    pages = [
        "/dashboard",
        "/dashboard/fragments/statusbar",
        "/dashboard/fragments/needs",
        "/dashboard/fragments/online",
        "/dashboard/classic",
    ]
    blob = "".join([(await c.get(p)).text for p in pages])
    for bad in (hub.admin, "token_hash", "ahk_", "xoxc-", "xoxd-", "sha256", "Bearer "):
        assert bad not in blob, bad
    # CONSOLE-TAB-GLITCH: Home now carries its cards, and with them the form stamps. Only the exact stamps this page should
    # hold (recomputed from this session's cookie and what the card shows) are set aside; any other 64-hex value still fails.
    stamps = await expected_stamps(hub, c)
    assert stamps and all(s in blob for s in stamps)
    assert not hex64(blob, stamps)  # no token hashes
    # positive control: a real token hash in the very fields that carry stamps is still caught
    row = await hub.db.fetchone("SELECT hash FROM tokens LIMIT 1")
    for leaked in (row["hash"], hashlib.sha256(hub.admin.encode()).hexdigest()):
        for field in (
            f'name="seen" value="{leaked}"',
            f'name="item" value="health:backup|{leaked}"',
        ):
            assert hex64(f'{blob}<input type="hidden" {field}>', stamps) == [leaked], field


def hex64(blob: str, expected: set[str]) -> list[str]:
    """Every 64-hex value in the text that is not one of the expected form stamps."""
    for value in expected:
        blob = blob.replace(value, "")
    return re.findall(r"\b[0-9a-f]{64}\b", blob)


async def expected_stamps(hub, c: httpx.AsyncClient) -> set[str]:
    data = await home.build(hub.db, hub.app.state, await _owner_ctx(hub), include_hidden=False)
    card = data["needs"]["card"]
    key = c.cookies[auth.COOKIE]
    rows = [*card["rows"], *card["notices"], *card["system_items"]]
    return {needs_card.stamp(key, r["seen"]) for r in rows}


async def test_online_strip_shows_presence_and_goals_progress(hub):
    hub.app.state.console_probe = fake_probe()
    await hub.make("w1")
    async with hub.db.write() as c:
        await c.execute("UPDATE agents SET machine='mini' WHERE id='w1'")
        await c.execute(
            "INSERT INTO presence(agent_id, status, task, heartbeat_at, connected) VALUES ('w1','busy','TASK-9 <i>x</i>', strftime('%Y-%m-%dT%H:%M:%fZ','now'), 1)"
            " ON CONFLICT(agent_id) DO UPDATE SET status='busy', task=excluded.task, heartbeat_at=excluded.heartbeat_at, connected=1"
        )
    from hub.goals import service as goals

    owner = await _owner_ctx(hub)
    g = await goals.create_goal(hub.db, owner, "Ship v1")
    t1, _ = await add_message(hub, "w1", body="a", kind="task", task=True)
    t2, _ = await add_message(hub, "w1", body="b", kind="task", task=True)
    await goals.link_task(hub.db, owner, t1, g["id"])
    await goals.link_task(hub.db, owner, t2, g["id"])
    async with hub.db.write() as c:
        await c.execute("UPDATE tasks SET state='completed' WHERE message_id=?", (t1,))
    c = await login(hub)
    html = (await c.get("/dashboard/activity")).text
    assert (
        "w1" in html and "mini" in html and "busy" in html and "TASK-9 &lt;i&gt;x&lt;/i&gt;" in html
    )
    assert (
        "Ship v1" in html
        and "1/2 tasks" in html
        and '<progress class="goal-bar" value="1" max="2"' in html
    )
    assert 'style="' not in html  # the CSP (default-src \'self\') blocks inline styles


async def _owner_ctx(hub):
    import json

    from hub.auth.deps import AuthContext

    row = await hub.db.fetchone(
        "SELECT id, kind, trust_tier, lifecycle, parent_id, scopes FROM agents WHERE id='ayman'"
    )
    scopes = frozenset(json.loads(row["scopes"]))
    return AuthContext(
        row["id"], row["kind"], row["trust_tier"], row["lifecycle"], row["parent_id"], scopes, "t"
    )


async def test_no_console_route_exists_on_the_public_app(tmp_path):

    from starlette.responses import PlainTextResponse

    from hub.app import create_app
    from hub.config import Settings
    from hub.public.app import create_public_app

    origin = "https://hub.example.com"
    st = Settings(db_path=str(tmp_path / "p.db"), reaper_interval_s=0, public_enabled=True,
                  public_allow_loopback=True, public_port=0, public_base_url=origin)  # fmt: skip
    app = create_app(st)
    async with app.router.lifespan_context(app):
        pub = create_public_app(app, st, app.state.public_mcp)

        def leaked() -> list[str]:
            return [
                p
                for r in pub.routes
                if (p := getattr(r, "path", "")).startswith("/dashboard")
                and type(getattr(r, "endpoint", None)).__name__ != "ConsolePassthrough"
            ]  # the PIN-gated passthrough (TASK-104) is the one allowed console route on the public app

        assert not leaked()
        pub.add_route(
            "/dashboard/x", lambda request: PlainTextResponse("x")
        )  # positive control: the scan sees a leak
        assert leaked() == ["/dashboard/x"]
        pub.routes.pop()
        c = httpx.AsyncClient(transport=httpx.ASGITransport(app=pub), base_url=origin)
        for p in (
            "/dashboard",
            "/dashboard/classic",
            "/dashboard/fragments/statusbar",
            "/dashboard/ack",
        ):
            for method in ("GET", "POST"):
                r = await c.request(method, p, headers={"HX-Request": "true"})
                assert r.status_code == 303 and r.headers["location"] == "/os/login", (
                    p,
                    method,
                    r.status_code,
                )
                assert "AGENT HUB" not in r.text
        # static assets are not secret and are served; they carry no data
        assert (await c.get("/dashboard/static/os.css")).status_code == 200


async def test_the_cache_serves_health_for_15_seconds_and_ago_formats():
    calls = []
    t = [0.0]
    cache = service.Cache(clock=lambda: t[0])
    await cache.get("h", 15, lambda: calls.append(1) or 1)
    t[0] = 10
    await cache.get("h", 15, lambda: calls.append(1) or 1)
    assert len(calls) == 1
    t[0] = 16
    await cache.get("h", 15, lambda: calls.append(1) or 1)
    assert len(calls) == 2
    assert service.ago(None) == "never" and service.ago("garbage") == "?"


OPS = "01OPSALERT0000000000000001"


async def _ops(hub, body, alert=None, mid=OPS):
    import json

    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO messages(id, room_id, sender_id, kind, body, data, created_at) VALUES"
            " (?,'room-ops','system','system',?,?, strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
            (mid, body, json.dumps({"alert": alert}) if alert else None),
        )


async def test_ops_bodies_are_truncated_in_needs_and_ops_panels(hub):
    hub.app.state.console_probe = fake_probe()
    await _ops(hub, "A" * 15000, "x_alert")
    c = await login(hub)
    top = (await c.get("/dashboard/activity")).text.split("Live activity")[
        0
    ]  # needs + #ops (the feed has its own 400 cap)
    assert "A" * 281 not in top and "A" * 270 in top and len(top) < 16000
    assert "A" * 281 not in (await c.get("/dashboard/fragments/needs")).text


async def test_recovered_notices_are_not_needs_you_items(hub):
    hub.app.state.console_probe = fake_probe()
    await _ops(hub, "Public exposure check recovered: fine", "public_exposure_recovered")
    await _ops(
        hub, "Token rotation due: agent x", "token-rotation:x", mid="01OPSALERT0000000000000002"
    )
    needs = (await (await login(hub)).get("/dashboard/fragments/needs")).text
    assert "recovered" not in needs and "Token rotation due" in needs


async def test_ack_is_csrf_protected_whitelisted_and_needs_a_real_ops_message(hub):
    hub.app.state.console_probe = fake_probe()
    await _ops(hub, "alert")
    c = await login(hub)
    data = {"kind": "ops_alert", "ref": OPS}
    assert (await c.post("/dashboard/ack", data=data)).status_code == 403
    assert (
        await c.post("/dashboard/ack", data=data, headers={**HX, "Origin": "http://evil.example"})
    ).status_code == 403
    assert (
        await c.post("/dashboard/ack", data={"kind": "anything", "ref": OPS}, headers=HX)
    ).status_code == 422
    assert (
        await c.post(
            "/dashboard/ack", data={"kind": "ops_alert", "ref": "01NOSUCHMESSAGE"}, headers=HX
        )
    ).status_code == 404
    assert (await c.post("/dashboard/ack", data=data, headers=HX)).status_code == 200
    n = await hub.db.fetchone("SELECT COUNT(*) AS n FROM ui_acks")
    assert n is not None and n["n"] == 1  # only the one valid ack was stored
    # pause from the status bar is the existing CSRF-protected route
    assert (await c.post("/dashboard/pause")).status_code == 403


async def test_exposure_chip_uses_the_watch_state(hub):
    from types import SimpleNamespace

    hub.app.state.console_probe = fake_probe()
    hub.app.state.settings = hub.app.state.settings.model_copy(update={"public_enabled": True})
    c = await login(hub)
    hub.app.state.exposure_watch = SimpleNamespace(last_ok=None)
    exp = 'Exposure (nothing public)</span><span class="sys-v '
    assert exp + 'warn">needs a look' in (await c.get("/dashboard/fragments/statusbar")).text
    hub.app.state.exposure_watch = SimpleNamespace(last_ok=False)
    assert exp + 'bad">down' in (await c.get("/dashboard/fragments/statusbar")).text
    hub.app.state.exposure_watch = SimpleNamespace(last_ok=True)
    assert exp + 'ok">OK' in (await c.get("/dashboard/fragments/statusbar")).text


def _htmx_eval_uses(root=None) -> list[tuple[str, str]]:
    import pathlib
    import re

    root = root or pathlib.Path(__file__).resolve().parents[2] / "hub" / "dashboard" / "templates"
    bad = []
    for f in root.rglob("*.html"):
        t = f.read_text()
        for m in re.finditer(r'hx-trigger=["\'][^"\']*\[', t):
            bad.append((f.name, m.group(0)))
        for m in re.finditer(r"hx-on[:\w-]*=|hx-vals=[\"']js:|hx-vars=|hx-headers=[\"']js:", t):
            bad.append((f.name, m.group(0)))
    return bad


async def test_templates_use_nothing_htmx_would_eval_and_the_login_post_carries_a_real_origin(hub):
    """Found in the browser (TASK-056): htmx config has allowEval=false, so hx-trigger filters / hx-on / js: values
    throw and the poll dies; and Referrer-Policy: no-referrer made browsers send `Origin: null` on the login POST, which
    the same-origin check (correctly) refuses, so nobody could sign in."""
    bad = _htmx_eval_uses()
    assert not bad, bad
    c = client(hub.app)
    r = await c.get("/dashboard/login")
    assert r.headers["referrer-policy"] == "same-origin"
    r = await c.post("/dashboard/login", data={"token": hub.admin}, headers={"Origin": "null"})
    assert r.status_code == 403  # a null Origin is still refused
    r = await c.post(
        "/dashboard/login", data={"token": hub.admin}, headers={"Origin": "http://test"}
    )
    assert r.status_code == 303


async def test_agents_page_and_drawer_reveal_hidden_characters(hub):
    """Seen in the browser (TASK-056): bidi text in a presence task / message rendered REVERSED in the agent card
    and drawer because that view model did not reveal it."""
    hub.app.state.console_probe = fake_probe()
    await hub.make("w1")
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO presence(agent_id, status, task, heartbeat_at, connected) VALUES ('w1','busy',?, strftime('%Y-%m-%dT%H:%M:%fZ','now'), 1)"
            " ON CONFLICT(agent_id) DO UPDATE SET status='busy', task=excluded.task, connected=1",
            ("idle‮ hidden",),
        )
    await add_message(hub, "w1", body="drawer‮text​")
    c = await login(hub)
    for path in ("/dashboard/agents", "/dashboard/agents/w1/drawer"):
        html = (await c.get(path)).text
        assert "‮" not in html and "​" not in html, path
        assert "[hidden U+202E]" in html, path


async def test_the_template_scan_catches_single_quoted_attributes(tmp_path):
    (tmp_path / "a.html").write_text("<div hx-trigger='every 2s [x==1]' hx-vals='js:{a:1}'>")
    (tmp_path / "b.html").write_text("<div hx-trigger='every 8s' hx-vals='{\"a\":1}'>")
    got = _htmx_eval_uses(tmp_path)
    assert {f for f, _ in got} == {"a.html"} and len(got) == 2


def ct_of(html: str) -> str:
    """The confirm token the server minted for a confirm panel (TASK-065)."""
    import re

    m = re.search(r'name="ct" value="([^"]+)"', html)
    assert m is not None, html[:300]
    return m.group(1)
