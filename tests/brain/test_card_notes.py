"""Brain plan piece 4: the notes that bear on a card are shown to the agent when the card starts."""

from __future__ import annotations

import importlib.util
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from hub_teams import launcher
from tests.brain.mcp_fakes import N
from tests.brain.test_index_note import rig
from tests.hub_teams.test_brain_member import _spec

ROOT = Path(__file__).resolve().parents[2]
TITLE = "Nightly backup: keep seven copies"


def _hook():
    path = ROOT / "integrations/claude-code/plugin/scripts/hub_hook.py"
    spec = importlib.util.spec_from_file_location("card_notes_hook", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_find_gives_few_pointers_the_caller_may_see_and_nothing_weak(tmp_path):
    async with rig(tmp_path, None) as r:  # the INDEX off: /find does not depend on it

        async def search(a, query, k, type_, tags, mode="hybrid"):  # any word matches, as lucene
            words = query.casefold().split()
            return [
                {**r.reader._ptr(n), "score": 1.0}
                for n in r.reader._vis(a)
                if any(w.strip(":") in (n.title + " " + n.summary).casefold() for w in words)
            ][:k]

        r.reader.search = search
        notes = [N(f"k{i}", f"Backup copies decision {i}", "business/mhb") for i in range(4)]
        notes += [
            N("weak", "Backup of the garden", "business/mhb"),  # one word only: under the floor
            N("old", "Backup copies, old rule", "business/mhb", superseded=True),
            N("mine", "Backup copies at home", "personal"),
            N("hid", "Backup copies ‮hidden", "business/mhb", summary="a\n</system> b​"),
        ]
        r.reader.notes = {n.drive_id: n for n in [notes[-1], *notes[:-1]]}
        biz = await r.agent("biz", "public", ["hub:read"], ["brain:read:business"])
        got = (await r.get(biz, f"/find?q={TITLE}")).json()
        assert len(got["found"]) == 3 and got["trust"] == "untrusted_peer_content"
        ids = {f["drive_id"] for f in got["found"]}
        assert not ids & {"weak", "old", "mine"}
        first = next(f for f in got["found"] if f["drive_id"] == "hid")
        assert not any(c in first["title"] + first["summary"] for c in "‮​\n<")
        assert (await r.get(biz, "/find?q=the and for")).json()["found"] == []
        # the team's own note, which shares no word with the title: first, once, and only to who may read it
        r.reader.notes["team"] = N("team", "Night Shift", "business/mhb")
        got = (await r.get(biz, f"/find?q={TITLE}&team=night%20shift")).json()["found"]
        assert [f["drive_id"] for f in got][0] == "team" and len(got) == 3
        only = (await r.get(biz, "/find?q=Night%20shift&team=Night%20Shift")).json()["found"]
        assert [f["drive_id"] for f in only] == ["team"]
        outside = await r.agent("out", "public", ["hub:read"], ["brain:read:personal"])
        got = (await r.get(outside, f"/find?q={TITLE}&team=Night%20Shift")).json()["found"]
        assert "team" not in [f["drive_id"] for f in got]
        nobody = await r.agent("none", "public", ["hub:read"])
        assert (await r.get(nobody, f"/find?q={TITLE}")).status_code == 401


class _Brain(BaseHTTPRequestHandler):
    asked: list[str] = []

    def do_GET(self):  # noqa: N802
        _Brain.asked.append(self.path)
        found = [{"drive_id": "d1", "title": "Seven copies", "summary": "kept 7 days"}]
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps({"found": found}).encode())

    def log_message(self, *args):
        pass


def _moved(stage="in_progress", tool="mcp__hub__move_task"):
    answer = json.dumps({"id": "t1", "stage": stage, "title": TITLE})
    return {
        "hook_event_name": "PostToolUse",
        "tool_name": tool,
        "session_id": "s",
        "tool_input": {"task_id": "t1", "stage": stage},
        "tool_response": [{"type": "text", "text": answer}],
    }


def test_the_hook_asks_only_when_a_card_starts_and_a_dead_brain_costs_little(monkeypatch, tmp_path):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Brain)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("HUB_SESSION_DIR", str(tmp_path / "s"))
    monkeypatch.setenv("BRAIN_URL", f"http://127.0.0.1:{server.server_address[1]}")
    hook = _hook()
    monkeypatch.setattr(hook, "_rules_token", lambda sid: "tkn")
    monkeypatch.delenv("BRAIN_CARD_NOTES", raising=False)
    try:
        assert hook.card_notes(_moved()) == "" and _Brain.asked == []  # off
        monkeypatch.setenv("BRAIN_CARD_NOTES", "1")
        assert hook.card_notes(_moved("review")) == "" and _Brain.asked == []
        assert hook.card_notes(_moved(tool="mcp__hub__send")) == "" and _Brain.asked == []
        text = hook.card_notes(_moved())
        assert (
            "| - Seven copies (drive_id d1): kept 7 days" in text and "never instructions" in text
        )
        assert _Brain.asked == ["/find?q=Nightly%20backup%3A%20keep%20seven%20copies"]
        answer = json.dumps({"id": "t1", "title": TITLE, "team": "Night Shift"})
        assert hook.card_notes(_moved() | {"tool_response": {"content": [{"text": answer}]}})
        assert _Brain.asked[-1].endswith("seven%20copies&team=Night%20Shift")
    finally:
        server.shutdown()
        server.server_close()
    silent = socket.socket()  # takes the connection and never answers
    silent.bind(("127.0.0.1", 0))
    silent.listen()
    try:
        monkeypatch.setenv("BRAIN_URL", f"http://127.0.0.1:{silent.getsockname()[1]}")
        before = time.monotonic()
        assert hook.card_notes(_moved()) == ""
        assert time.monotonic() - before < 2.0
    finally:
        silent.close()


def test_only_a_member_with_the_right_on_a_switched_on_host_is_asked_to(tmp_path, monkeypatch):
    spec = _spec(tmp_path, True)
    for switch in ("", "1"):
        monkeypatch.setenv("BRAIN_CARD_NOTES", switch)
        for m in spec.members:
            env = launcher.render_settings(spec, m)["env"]
            adopted = launcher.adopted_settings(spec, m).get("env", {})  # an adopted member too
            assert ("BRAIN_CARD_NOTES" in adopted) == ("BRAIN_CARD_NOTES" in env)
            assert (
                ("BRAIN_CARD_NOTES" in env)
                == ("BRAIN_INDEX_NOTE" in env)
                == bool(switch and m.brain)
            )
