# ruff: noqa: F811
"""`hub-card restart <member>`: the lead's own command for the hub's member restart; asked again it says whether it happened."""

from __future__ import annotations

import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from hub_teams.assets import hub_card


class Hub(BaseHTTPRequestHandler):
    seen: list[str] = []
    answer: tuple[int, dict] = (200, {"run": {"id": "R"}})

    def _say(self, status: int, body: dict) -> None:
        out = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def do_GET(self):  # noqa: N802
        self._say(200, {"teams": [{"team": "kg2"}]})

    def do_POST(self):  # noqa: N802
        self.rfile.read(int(self.headers["Content-Length"]))
        self.seen.append(f"{self.headers['Authorization']} {self.path}")
        self._say(*self.answer)

    def log_message(self, *a):
        pass


@pytest.fixture
def card(monkeypatch, tmp_path, capsys):
    server = ThreadingHTTPServer(("127.0.0.1", 0), Hub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    for key, value in {"HUB_URL": f"http://127.0.0.1:{server.server_port}", "HUB_TOKEN": "mine",
                       "HUB_PIPELINE_STATE": str(tmp_path / "cards"), "TEAMS_STATE_DIR": str(tmp_path / "teams")}.items():  # fmt: skip
        monkeypatch.setenv(key, value)
    (tmp_path / "teams" / "supervisor").mkdir(parents=True)
    Hub.seen, Hub.answer = [], (200, {"run": {"id": "R"}})

    def run(**supervisor) -> tuple[int, str, str]:
        if supervisor:
            (tmp_path / "teams" / "supervisor" / "kg2.json").write_text(json.dumps(supervisor))
        rc = hub_card.main(["restart", "kg2-engineer-1"])
        got = capsys.readouterr()
        return rc, got.out.strip(), got.err.strip()

    yield run
    server.shutdown()


def test_it_asks_once_with_the_callers_own_identity_and_then_says_whether_it_happened(card):
    assert card() == (0, "queued, happens at the next idle moment", "")
    assert Hub.seen == ["Bearer mine /v1/teams/kg2/members/kg2-engineer-1/restart"]
    assert card(restart_asked=["kg2-engineer-1"])[1].startswith("not yet (asked ")
    assert card(restart_asked=[], restarted={"kg2-engineer-1": time.time() - 9000})[1].startswith("its machine has not")  # fmt: skip
    assert card(restarted={"kg2-engineer-1": time.time()})[1].startswith("done: kg2-engineer-1")
    assert len(Hub.seen) == 1
    assert card()[1] == hub_card.RESTART_TOLD and len(Hub.seen) == 2  # done with: this is a new one


def test_what_the_hub_refuses_is_said_and_not_remembered(card):
    Hub.answer = (403, {"detail": "only Ayman or this team's own lead can restart a member"})
    for _ in range(2):
        rc, out, err = card()
        assert rc == 1 and out == "" and "own lead" in err
    assert len(Hub.seen) == 2


def test_from_another_machine_it_says_that_it_cannot_see(card):
    card()
    assert "cannot be seen from here" in card()[1]


def test_without_a_token_or_a_name_it_does_nothing(card, monkeypatch):
    assert hub_card.main(["restart"]) == 2
    monkeypatch.delenv("HUB_TOKEN")
    monkeypatch.delenv("HUB_TOKEN_FILE", raising=False)
    assert card()[0] == 1 and Hub.seen == [] and "HUB_TOKEN" not in os.environ
