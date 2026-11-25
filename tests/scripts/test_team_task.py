"""scripts/team-task.sh (TASK-188): one line mirrors a file-board move into the hub pipeline, with the caller's own token (never on argv)."""

from __future__ import annotations

import json
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "team-task.sh"
SEEN: list[dict] = []


class H(BaseHTTPRequestHandler):
    def _go(self) -> None:
        n = int(self.headers.get("content-length") or 0)
        body = json.loads(self.rfile.read(n) or "null")
        SEEN.append(
            {
                "m": self.command,
                "p": self.path,
                "auth": self.headers.get("authorization"),
                "body": body,
            }
        )
        out = json.dumps({"id": "01TASK", "stage": "backlog"}).encode()
        self.send_response(201)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    do_POST = do_PUT = _go

    def log_message(self, *a) -> None:  # noqa: ANN002
        return


def run(*args: str, token: str = "ahk_testtoken123", extra: dict | None = None):
    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    env = {
        "PATH": "/usr/bin:/bin:/opt/homebrew/bin",
        "HUB_URL": f"http://127.0.0.1:{srv.server_port}/mcp",
        "HOME": "/nonexistent",
        **({"HUB_TOKEN": token} if token else {}),
        **(extra or {}),
    }
    try:
        return subprocess.run(
            [str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=30, check=False
        )
    finally:
        srv.shutdown()


def test_add_stage_done_block_hit_the_pipeline_routes_with_the_callers_token():
    SEEN.clear()
    r = run("add", "kg2", 'Wire "the" API', "kg2-engineer-1", "high")
    assert r.returncode == 0 and r.stdout.strip() == "01TASK", r.stderr
    assert SEEN[-1]["p"] == "/v1/teams/kg2/tasks" and SEEN[-1]["body"] == {
        "title": 'Wire "the" API',
        "assignee": "kg2-engineer-1",
        "priority": "high",
    }
    assert SEEN[-1]["auth"] == "Bearer ahk_testtoken123"
    assert run("stage", "01TASK", "in_progress", "started").returncode == 0
    assert (
        SEEN[-1]["m"] == "PUT"
        and SEEN[-1]["p"] == "/v1/tasks/01TASK/stage"
        and SEEN[-1]["body"] == {"stage": "in_progress", "note": "started"}
    )
    assert run("done", "01TASK").returncode == 0 and SEEN[-1]["body"] == {"stage": "complete"}
    assert run("block", "01TASK", "agent", "lead", "need a review").returncode == 0
    assert SEEN[-1]["p"] == "/v1/tasks/01TASK/block" and SEEN[-1]["body"] == {
        "on_kind": "agent",
        "on_id": "lead",
        "reason": "need a review",
    }


def test_the_token_never_appears_in_output_and_missing_auth_or_args_fail_clearly():
    r = run("add", "kg2", "T")
    assert "ahk_testtoken123" not in r.stdout + r.stderr
    none = run("add", "kg2", "T", token="")
    assert none.returncode == 2 and "HUB_TOKEN" in none.stderr
    assert run("add", "kg2", token="x").returncode == 2  # missing title
    assert run("nonsense", token="x").returncode == 2
