"""scripts/oauth_smoke.py (TASK-066) against the in-process private + public apps with the OAuth server on: the whole flow
passes, nothing secret reaches the table, each failure shape is a FAIL (not a crash), and cleanup really cleans up."""

from __future__ import annotations

import importlib.util
import re
import sqlite3
import sys
from pathlib import Path

from tests.public.test_oauth import ORIGIN, rig  # noqa: F401  (fixture)

SPEC = importlib.util.spec_from_file_location(
    "oauth_smoke", Path(__file__).resolve().parents[2] / "scripts" / "oauth_smoke.py"
)
assert SPEC is not None and SPEC.loader is not None
sm = importlib.util.module_from_spec(SPEC)
sys.modules["oauth_smoke"] = sm
SPEC.loader.exec_module(sm)


def make_ctx(rig, *, keep=False, admin=None, client_id=None):  # noqa: F811
    path = Path(rig.hub.app.state.settings.db_path)
    seed, unseed = (None, None) if client_id else sm.db_seeders(path)
    pub_set, all_set = sm.tool_sets()
    return sm.Ctx(
        rig.client,
        rig.private,
        admin or rig.hub.admin,
        ORIGIN,
        "ab12cd",
        keep,
        seed,
        unseed,
        client_id,
        pub_set,
        all_set,
    ), path


def statuses(rows):
    return {r.name: r.status for r in rows}


def audit_actions(path):
    con = sqlite3.connect(path)
    try:
        return [r[0] for r in con.execute("SELECT action FROM audit_log ORDER BY at")]
    finally:
        con.close()


def client_rows(path):
    con = sqlite3.connect(path)
    try:
        return con.execute(
            "SELECT client_id FROM oauth_clients WHERE client_id LIKE '%oauth-smoke%'"
        ).fetchall()
    finally:
        con.close()


async def test_the_whole_flow_passes_and_cleans_up(rig):  # noqa: F811
    c, path = make_ctx(rig)
    rows = await sm.run(c)
    st = statuses(rows)
    assert all(v == "PASS" for v in st.values()), sm.render(rows)
    assert {
        "discovery",
        "register",
        "authorize",
        "approve",
        "token",
        "mcp initialize",
        "mcp tools/list",
        "mcp whoami",
        "mcp send DM",
        "revoke",
        "revoked token",
        "revoked refresh",
    } <= set(st)
    acts = audit_actions(path)
    assert "oauth.authorize" in acts and "oauth.approve" in acts and "oauth.revoke" in acts
    # the DM really arrived, from the connector's agent, with the marker
    dm = await rig.hub.db.fetchone(
        "SELECT body, sender_id FROM messages WHERE body LIKE 'oauth smoke %'"
    )
    assert (
        dm is not None
        and dm["body"] == "oauth smoke ab12cd"
        and "oauth-smoke-ab12cd" in dm["sender_id"]
    )
    assert client_rows(path) == []  # the seeded test client is gone
    live = await rig.hub.db.fetchone(
        "SELECT 1 FROM agents WHERE id LIKE '%oauth-smoke-ab12cd%' AND revoked_at IS NULL"
    )
    assert live is None  # the connector agent is revoked


async def test_nothing_secret_is_ever_in_the_output(rig):  # noqa: F811
    c, _ = make_ctx(rig)
    rows = await sm.run(c)
    text = sm.render(rows)
    for secret in (c.access, c.refresh, c.secret, c.rid, c.verifier, rig.hub.admin):
        assert secret and secret not in text
    assert not re.search(r"\bahk_|\bahr_|[A-Za-z0-9_-]{40,}", text), text


async def test_keep_leaves_the_connection_and_the_client_in_place(rig):  # noqa: F811
    c, path = make_ctx(rig, keep=True)
    rows = await sm.run(c)
    st = statuses(rows)
    assert st["revoke"] == "SKIP" and "FAIL" not in st.values()
    assert client_rows(path) != []
    assert (
        await rig.hub.db.fetchone(
            "SELECT 1 FROM agents WHERE id LIKE '%oauth-smoke-ab12cd%' AND revoked_at IS NULL"
        )
        is not None
    )
    # the kept token still works (positive control for the revoke assertions above)
    s, _ = await sm.rpc(c, "tools/list", {}, {}, 5)
    assert s == 200


async def test_a_wrong_admin_token_fails_at_approve_and_later_steps_skip(rig):  # noqa: F811
    c, path = make_ctx(rig, admin="ahk_not_the_owner")
    st = statuses(await sm.run(c))
    assert st["approve"] == "FAIL" and st["token"] == "SKIP" and st["mcp"] == "SKIP"
    assert client_rows(path) == []  # still cleaned up after a failure


async def test_an_unregistered_client_fails_at_authorize(rig):  # noqa: F811
    c, _ = make_ctx(rig, client_id="https://not-known.example.org/client.json")
    st = statuses(await sm.run(c))
    assert st["authorize"] == "FAIL" and st["approve"] == "SKIP"


async def test_discovery_fails_when_the_oauth_server_is_off(rig, monkeypatch):  # noqa: F811
    async def not_found(*a, **k):
        raise AssertionError  # pragma: no cover

    c, _ = make_ctx(rig)
    c.base = "https://elsewhere.example.net"  # the documents name the real origin, so they must not match
    st = statuses(await sm.run(c))
    assert st["discovery"] == "FAIL"


async def test_tools_list_fails_when_a_private_only_tool_is_exposed(rig):  # noqa: F811
    c, _ = make_ctx(rig)
    private_only = sorted(c.all_tools - c.public_tools)
    assert private_only  # the sets differ
    c.public_tools = c.public_tools - {
        next(iter(c.public_tools))
    }  # pretend one public tool is private-only
    st = statuses(await sm.run(c))
    assert st["mcp tools/list"] == "FAIL"  # positive control: the check can fail


def test_urls_and_setup_errors_are_exit_2(monkeypatch, capsys):
    monkeypatch.delenv("HUB_TOKEN_ADMIN", raising=False)
    assert sm.main(["--base", "http://plain.example.org"]) == 2
    assert sm.main(["--private", "http://evil.example.org:8700"]) == 2
    assert sm.main(["--base", "https://x.example.org/path"]) == 2
    assert sm.main(["--base", "https://x.example.org"]) == 2  # no token
    assert "HUB_TOKEN_ADMIN" in capsys.readouterr().err
    monkeypatch.setenv("HUB_TOKEN_ADMIN", "x")
    assert sm.main(["--base", "https://x.example.org", "--db", "/nonexistent/hub.db"]) == 2


def test_the_shell_wrapper_refuses_without_the_admin_token():
    import subprocess

    root = Path(__file__).resolve().parents[2]
    p = subprocess.run(
        [str(root / "scripts" / "oauth-smoke.sh")],
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin"},
    )
    assert p.returncode == 2 and "HUB_TOKEN_ADMIN" in p.stderr


async def test_whoami_fails_for_extra_scopes_or_a_non_public_tier(rig):  # noqa: F811
    c, _ = make_ctx(rig, keep=True)
    assert "FAIL" not in statuses(await sm.run(c)).values()
    async with rig.hub.db.write() as cx:
        await cx.execute(
            'UPDATE agents SET scopes=\'["hub:read","hub:send","hub:tasks"]\' WHERE id=?',
            (c.agent,),
        )
    c.rows.clear()
    await sm.mcp(c)
    assert statuses(c.rows)["mcp whoami"] == "FAIL"  # more than was approved
    async with rig.hub.db.write() as cx:
        await cx.execute(
            'UPDATE agents SET scopes=\'["hub:read","hub:send"]\' WHERE id=?', (c.agent,)
        )
    c.rows.clear()
    await sm.mcp(c)
    assert statuses(c.rows)["mcp whoami"] == "PASS"  # back to the approved set: positive control
