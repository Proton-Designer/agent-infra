"""Item 41, the whole way on a throwaway hub: a made-up conversation file, read by the machine's reader, told over real HTTP; the lead
presses with hub-card, Ayman presses in a real browser, and the answers hang on the cards."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from hub_teams import refusals
from hub_teams.api import HttpHubApi
from tests.console.browser_page import find_browser
from tests.console.test_chat_follow import qa

pytestmark = pytest.mark.serial  # a real browser

ROOT = Path(__file__).resolve().parents[2]
LEAD, E1 = "kg-lead-1", "kg-engineer-1"
SECRET = "the secret words of this conversation"


def refused(path: Path) -> list[dict[str, str]]:
    """A made-up conversation whose last turn the model refused, as the machine reads it."""
    message = {
        "model": "claude-opus-5-6", "stop_reason": "refusal", "content": [{"type": "text", "text": SECRET}],
        "stop_details": {"type": "refusal", "category": "cyber", "explanation": SECRET},
    }  # fmt: skip
    path.write_text(
        json.dumps({"type": "user", "message": {"role": "user", "content": SECRET}}) + "\n"
        + json.dumps({"type": "assistant", "timestamp": datetime.now(UTC).isoformat(), "message": message}) + "\n"
    )  # fmt: skip
    return refusals.of(path, True)


def test_from_the_conversation_file_to_the_answer_on_the_card(monkeypatch) -> None:
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    plain = qa.clean_env
    monkeypatch.setattr(qa, "clean_env", lambda extra: plain(extra | {"HUB_REFUSAL_ROUTE": "1"}))
    tmp = Path(tempfile.mkdtemp(prefix="refusal-")).resolve()
    hub = browser = None
    try:
        db = tmp / "hub.db"
        owner = qa.hub_cli(tmp, db, "init")
        hub, port = qa.start_hub_free(tmp, db)
        base = f"http://127.0.0.1:{port}"

        def call(token: str, method: str, path: str, body: dict | None = None) -> dict:
            r = httpx.request(method, base + path, json=body, headers={"Authorization": f"Bearer {token}"}, timeout=30)  # fmt: skip
            assert r.status_code < 300, r.text
            return r.json() if r.content else {}

        members = [
            {"key": "lead", "role_title": "Team lead", "role_key": "lead", "model": "opus"},
            {"key": "e1", "role_title": "Engineer", "role_key": "engineer", "model": "opus", "parent_key": "lead"},
        ]  # fmt: skip
        call(owner, "POST", "/v1/teams", {"id": "kg", "name": "Kg", "kind": "claude_code", "host": "mini", "home_dir": "/Users/someone/dev/kg", "purpose": "tries the button", "members": members})  # fmt: skip
        tok = {
            a: qa.hub_cli(
                tmp, db, "agent", "create", a, "--kind", "claude_code", "--machine", "mini"
            )
            for a in (LEAD, E1)
        }
        call(owner, "POST", "/v1/teams/kg/room/sync")
        host = HttpHubApi(base, owner)

        def card(title: str) -> str:
            k = call(tok[LEAD], "POST", "/v1/teams/kg/tasks", {"title": title, "details": "Two coats."})["id"]  # fmt: skip
            call(tok[E1], "PUT", f"/v1/tasks/{k}/stage", {"stage": "in_progress"})
            time.sleep(0.01)  # the refusal comes after it was taken up
            fact = {
                "agent_id": E1,
                "state": "idle",
                "ctx_pct": None,
                "refusals": refused(tmp / f"{k}.jsonl"),
            }
            host.member_state("kg", "mini", [fact])
            con = sqlite3.connect(db)
            got = con.execute("SELECT on_id FROM task_blockers WHERE task_id=? AND resolved_at IS NULL", (k,)).fetchall()  # fmt: skip
            con.close()
            assert got == [(LEAD,)]
            return k

        # the lead, with the command
        first = card("Paint the shed")
        env = os.environ | {"HUB_URL": base, "HUB_TOKEN": tok[E1]}
        cmd = [
            sys.executable,
            str(ROOT / "hub_teams/assets/hub_card.py"),
            "another-model",
            first,
        ]
        no = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=30)
        assert no.returncode == 1 and "only Ayman" in no.stderr  # its own card: not by itself
        yes = subprocess.run(
            cmd, env=env | {"HUB_TOKEN": tok[LEAD]}, capture_output=True, text=True, timeout=30
        )
        assert yes.returncode == 0 and "not checked" in yes.stdout, yes.stderr

        # Ayman, with the button
        call(tok[LEAD], "POST", f"/v1/tasks/{first}/unblock", {"note": "read it"})
        call(tok[E1], "PUT", f"/v1/tasks/{first}/stage", {"stage": "review"})
        second = card("Paint the door")
        browser = qa.start_browser(exe, tmp, 0)
        page = qa.Page(qa.browser_port(tmp, browser))
        page.origin = base
        qa.login(page, base, owner)
        page.size(1280, 1000, False)
        show = f"/dashboard/work/loose/{second}"

        def open_card() -> None:
            page.goto(f"{base}/dashboard/work", 1.0)
            page.js(f"{{const a = document.createElement('a'); a.dataset.drawer = '{show}'; document.body.append(a); a.click();}} 1")  # fmt: skip
            qa.until(page, "!!document.querySelector('[data-qa=task-refused]')", "the card")
            time.sleep(1)  # the drawer has slid in: a click lands where it was aimed

        open_card()
        page.click("[data-qa=another-model] button")
        qa.until(page, "!document.querySelector('[data-qa=another-model]')", "the press")
        time.sleep(0.5)
        open_card()
        said = page.js("document.querySelector('[data-qa=task-refused]').textContent")
        assert "By another model, not checked" in said and "computer security" in said, said
        assert not page.js("!!document.querySelector('[data-qa=another-model]')")
        assert not page.problems, page.problems
        if keep := os.environ.get("REFUSAL_SHOT"):
            page.shot(Path(keep))
        assert SECRET.encode() not in db.read_bytes() + (tmp / "hub.db-wal").read_bytes()
    finally:
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)
