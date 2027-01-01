# ruff: noqa: F811
"""PIPELINE-TRUTH phase E: dispatch is a card that wakes its assignee; the lead or the owner can reassign a card."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from hub.gates import directive_fields
from hub_teams.assets import hub_card
from tests.console.test_console import HX, login
from tests.delivery.conftest import hub  # noqa: F401
from tests.teams.test_truth import E1, card, repo, setup, state_of  # noqa: F401

E2 = "kg2-engineer-2"
LEAD = "kg2-lead-1"


async def move(team, task: str, to: str, who: str):
    return await team.call(who, "POST", f"/v1/tasks/{task}/reassign", json={"assignee": to})


async def owner_of(hub, task: str) -> str:
    return (await hub.db.fetchone("SELECT assignee_id FROM tasks WHERE message_id=?", (task,)))[
        "assignee_id"
    ]


async def test_the_lead_and_the_owner_reassign_an_open_card(hub, repo):
    team = await setup(hub, repo)
    other = next(
        r["agent_id"]
        for r in await hub.db.fetchall("SELECT agent_id FROM team_members WHERE team_id='kg2'")
        if r["agent_id"] not in (E1, LEAD)
    )
    task = await card(hub, team, "Move me", "in_progress")
    assert (await move(team, task, other, "e1")).status_code == 403
    assert (await move(team, task, "nobody", "lead")).status_code == 422
    r = await move(team, task, other, "lead")
    assert r.status_code == 200, r.text
    assert await owner_of(hub, task) == other and await state_of(hub, task) == "working"
    told = await hub.db.fetchall(
        "SELECT body FROM messages WHERE json_extract(data,'$.kind')='task_reassigned' ORDER BY rowid"
    )
    assert [t["body"].split(":")[0] for t in told] == [
        "Yours now (in_progress)",
        f"No longer yours, now {other}",
    ]
    c_ = await login(hub)
    popup = (await c_.get(f"/dashboard/work/tasks/{task}")).text
    assert 'data-qa="task-reassign"' in popup
    # the card's owner is preselected: a plain submit moves nothing
    form = popup.split('data-qa="task-reassign"')[1].split("</form>")[
        0
    ]  # the priority has its own select
    assert f'<option value="{other}" selected>' in form and form.count(" selected>") == 1
    url = f"/dashboard/work/tasks/{task}/reassign"
    assert (await c_.post(url, data={"assignee": E1})).status_code == 403  # no CSRF header
    assert (await c_.post(url, data={"assignee": E1}, headers=HX)).status_code == 200
    assert await owner_of(hub, task) == E1
    await team.call("e1", "PUT", f"/v1/tasks/{task}/stage", json={"stage": "complete"})
    assert (await move(team, task, other, "lead")).status_code == 409


class Hub(BaseHTTPRequestHandler):
    seen: list[tuple[str, str, dict]] = []

    def _answer(self, body: dict) -> None:
        out = json.dumps(body).encode()
        self.send_response(201 if self.command == "POST" else 200)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def do_GET(self):  # noqa: N802
        self.seen.append(("GET", self.path, {}))
        self._answer({"teams": [{"team": "kg2"}]})

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.seen.append(("POST", self.path, body))
        self._answer({"id": "CARD1"})

    def log_message(self, *a):
        pass


def test_dispatch_creates_the_card_for_the_assignee(monkeypatch, capsys, tmp_path):
    server = ThreadingHTTPServer(("127.0.0.1", 0), Hub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("HUB_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("HUB_TOKEN", "t")
    spec = tmp_path / "SPEC.md"
    spec.write_text(
        "# Build\n- done_when: tests pass\n  may_touch: hub/x\nreturn_format: branch @sha\n"
    )
    try:
        assert hub_card.main(["dispatch", E2, "Build the thing", "--spec", str(spec)]) == 0
    finally:
        server.shutdown()
    said = capsys.readouterr()
    assert said.out.strip() == "CARD1" and said.err == ""
    details = f"Spec: {spec}\ndone_when: tests pass\nmay_touch: hub/x\nreturn_format: branch @sha"
    assert Hub.seen[-1] == (
        "POST",
        "/v1/teams/kg2/tasks",
        {"title": "Build the thing", "details": details, "assignee": E2},
    )
    assert directive_fields.missing(details) == []  # enforce mode would take it
    assert hub_card.main(["dispatch", E2, "no spec"]) == 2


def test_dispatch_takes_the_fields_from_options_and_makes_nothing_up(monkeypatch, capsys, tmp_path):
    server = ThreadingHTTPServer(("127.0.0.1", 0), Hub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("HUB_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("HUB_TOKEN", "t")
    spec = tmp_path / "SPEC.md"
    spec.write_text("done_when: from the file\n")
    base = ["dispatch", E2, "T", "--spec", str(spec), "--team", "kg2"]
    try:
        assert hub_card.main([*base, "--done-when", "given wins", "--may-touch", "a b"]) == 0
        sent = Hub.seen[-1][2]["details"]
        err = capsys.readouterr().err
        assert hub_card.main([*base, "--nonsense", "x"]) == 2
    finally:
        server.shutdown()
    assert (
        "done_when: given wins" in sent and "may_touch: a b" in sent and "return_format" not in sent
    )
    assert "no return_format" in err


def test_dispatch_marks_a_report_card_with_a_kind_line(monkeypatch, tmp_path):
    from hub.teams import derive

    server = ThreadingHTTPServer(("127.0.0.1", 0), Hub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("HUB_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("HUB_TOKEN", "t")
    spec = tmp_path / "SPEC.md"
    spec.write_text("done_when: report sent\nmay_touch: nothing\nreturn_format: a note\n")
    try:
        assert (
            hub_card.main(["dispatch", E2, "Audit it", "--spec", str(spec), "--kind", "report"])
            == 0
        )
        assert hub_card.main(["dispatch", E2, "Build it", "--spec", str(spec)]) == 0
    finally:
        server.shutdown()
    posts = [b for m, _, b in Hub.seen if m == "POST"]
    marked, plain = posts[-2]["details"], posts[-1]["details"]
    assert derive._is_report("Audit it", marked) and not derive._is_report("Build it", plain)  # noqa: SLF001
