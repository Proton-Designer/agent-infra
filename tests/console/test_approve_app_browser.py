"""Item 32, in a real browser: a new app's request stands on Home, its form names the app and ticks read and send, one press does it."""

from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
from pathlib import Path

import pytest

from tests.console.browser_page import find_browser
from tests.console.test_chat_follow import qa

pytestmark = pytest.mark.serial  # a real browser

CB = "https://chatgpt.com/connector_platform_oauth_redirect"


def test_one_press_on_security_connects_chatgpt_as_chatgpt_with_read_and_send(monkeypatch) -> None:
    env = (
        qa.clean_env
    )  # the throwaway hub has its own sign-in server off; the form stands only where it is on
    monkeypatch.setattr(
        qa, "clean_env", lambda extra: env({**extra, "HUB_PUBLIC_OAUTH_ENABLED": "1"})
    )
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    tmp = Path(tempfile.mkdtemp(prefix="approve-app-")).resolve()
    hub = browser = None
    try:
        db = tmp / "hub.db"
        owner = qa.hub_cli(tmp, db, "init")
        hub, port = qa.start_hub_free(tmp, db)
        base = f"http://127.0.0.1:{port}"
        con = sqlite3.connect(db)
        later = "2099-01-01T00:00:00.000Z"
        con.execute(
            "INSERT OR REPLACE INTO hub_state(key, value, updated_at) VALUES ('board_mode','on',?)",
            (later,),
        )
        con.execute(
            "INSERT INTO oauth_clients(client_id,name,redirect_uris,fetched_at,expires_at,registered,auth_method)"
            " VALUES ('dcr-try','Some app',?,?,?,1,'none')",
            (json.dumps([CB]), "2027-01-02T00:00:00.000Z", later),
        )
        con.execute(
            "INSERT INTO oauth_requests(id,secret_hash,client_id,client_name,redirect_uri,scope_requested,resource,code_challenge,"
            "status,created_at,expires_at) VALUES ('01TRY000000000000000ABC123','x','dcr-try','Some app',?,'hub:read hub:send',?,?,"
            "'pending','2027-01-02T12:00:00.000Z',?)",
            (CB, f"{base}/mcp", "c" * 43, later),
        )
        con.commit()

        browser = qa.start_browser(exe, tmp, 0)
        page = qa.Page(qa.browser_port(tmp, browser))
        page.origin = base
        qa.login(page, base, owner)
        page.goto(f"{base}/dashboard", 1.5)
        qa.until(
            page,
            "document.body.innerText.includes('chatgpt.com wants to connect')",
            "the row on Home",
        )
        page.goto(f"{base}/dashboard/security", 1.0)
        form = "document.querySelector('#oauth-panel form')"
        qa.until(page, f"!!{form}", "the request's form")
        assert page.js(f"{form}.querySelector('select[name=kind]').value") == "chatgpt"
        ticked = (
            f"[...{form}.querySelectorAll('input[name=scope]:checked')].map(x => x.value).join()"
        )
        assert page.js(ticked) == "hub:read,hub:send"
        assert "sends messages and replies in its name" in page.js(f"{form}.innerText")
        page.js(f"{form}.querySelector('button:not([type=button])').click(); 1")
        qa.until(
            page,
            "document.querySelector('#oauth-panel').innerText.includes('No connector is waiting')",
            "approved",
        )
        kind, scopes = con.execute(
            "SELECT a.kind, a.scopes FROM oauth_grants g JOIN agents a ON a.id=g.agent_id WHERE g.client_id='dcr-try'"
        ).fetchone()
        con.close()
        assert kind == "chatgpt" and {"hub:read", "hub:send"} <= set(json.loads(scopes))
        assert not page.problems, page.problems
    finally:
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)
