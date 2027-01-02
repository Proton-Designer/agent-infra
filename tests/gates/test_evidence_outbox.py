"""A result a session's hook saw is on this machine until the hub has said yes to it, whatever happens in between."""

from __future__ import annotations

import http.server
import importlib.util
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from tests.gates.test_fields_and_admissions import hook

ROOT = Path(__file__).parents[2]
HOOK = ROOT / "integrations/claude-code/plugin/scripts/hub_hook.py"
ME = "kg2-engineer-2"
JOB = {"cmd": "pytest -q good", "exit": 0, "cwd": "/tmp"}


@pytest.fixture
def h(tmp_path, monkeypatch):
    m: Any = hook()
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    monkeypatch.setenv("HUB_SESSION_DIR", str(state))
    monkeypatch.setenv("HUB_TOKEN", "tok-abc")
    monkeypatch.setenv("AGENT_TEAM_AGENT", ME)
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    m.state = state
    return m


def bash(cmd: str, **more) -> dict:
    return {"hook_event_name": "PostToolUse", "tool_name": "Bash", "session_id": "s-1", "cwd": "/tmp",
            "tool_input": {"command": cmd}, **more}  # fmt: skip


class Hub:
    """What the hub answers: `status` for everything, or `bad` words that make it refuse the whole call."""

    def __init__(self, h, monkeypatch):
        self.h, self.rows, self.reports, self.sizes = h, [], [], []
        self.status, self.bad = None, ""
        monkeypatch.setattr(h, "call", self.call)

    def call(self, _method, _path, _token, body, _timeout=4.0):
        if self.status is not None:
            raise self.h.HubError(self.status)
        self.sizes.append(len(body["rows"]))
        if self.bad and self.bad in json.dumps(body["rows"]):
            raise self.h.HubError(422)
        self.rows += body["rows"]
        self.reports.append(body["recorder"])
        return {"kept": len(body["rows"]), "skipped": []}

    @property
    def cmds(self) -> list[str]:
        return [r["cmd"] for r in self.rows]


@pytest.fixture
def at_hub(h, monkeypatch):
    return Hub(h, monkeypatch)


def said(h) -> str:
    log = h.state / "hook.log"
    return log.read_text() if log.exists() else ""


def waiting(h) -> str:
    folder = h.state / "evidence"
    boxes = folder.glob("*.jsonl") if folder.exists() else []
    return "".join(p.read_text() for p in boxes if ".refused." not in p.name)


def test_a_long_outage_loses_nothing_and_goes_out_in_batches(h, at_hub):
    at_hub.status = 0
    for i in range(70):
        h.record_evidence(bash(f"pytest -q t{i}"), False)
    at_hub.status = None
    h.record_evidence(bash("git status"), False)
    assert at_hub.cmds == [f"pytest -q t{i}" for i in range(70)] + ["git status"]
    assert max(at_hub.sizes) == 50 and waiting(h) == ""
    last = at_hub.reports[-1]
    assert (last["seen"], last["accepted"] + last["waiting"]) == (71, 71)  # nothing lost


@pytest.mark.parametrize("status", [0, 401, 403, 404, 405, 408, 429, 500, 503])
def test_without_a_yes_the_result_stays(h, at_hub, monkeypatch, status):
    at_hub.status = status
    h.record_evidence(bash("pytest -q x"), False)
    h.record_evidence(bash("pytest -q y"), False)  # recording goes on, also while sending is paused
    assert "pytest -q x" in waiting(h) and "pytest -q y" in waiting(h)
    at_hub.status = None
    later = time.time() + 3600
    monkeypatch.setattr(h.time, "time", lambda: later)
    h.record_evidence({**bash(""), "hook_event_name": "PreToolUse"}, False)
    assert at_hub.cmds == ["pytest -q x", "pytest -q y"]


def test_a_404_for_one_agent_pauses_only_its_own_sending(h, at_hub, monkeypatch):
    at_hub.status = 404
    h.record_evidence(bash("git status"), False)
    assert "results are kept and sent later" in said(h)
    at_hub.status = None
    h.record_evidence(bash("pytest -q mine"), False)
    assert at_hub.rows == [] and "pytest -q mine" in waiting(h)
    monkeypatch.setenv("HUB_TOKEN", "tok-other")
    monkeypatch.setenv("AGENT_TEAM_AGENT", "kg2-engineer-3")
    h.record_evidence(bash("pytest -q other"), False)
    assert at_hub.cmds == ["pytest -q other"]


def test_a_row_refused_for_good_is_set_aside_and_costs_no_neighbour(h, at_hub):
    at_hub.status = 0
    for cmd in ("one", "BAD", "three", "four"):
        h.record_evidence(bash(cmd), False)
    at_hub.status, at_hub.bad = None, "BAD"
    h.record_evidence(bash("five"), False)
    assert at_hub.cmds == ["one", "three", "four", "five"] and waiting(h) == ""
    (aside,) = (h.state / "evidence").glob("*.refused.jsonl")
    assert "BAD" in aside.read_text() and "1 result(s) set aside" in said(h)
    at_hub.bad = ""
    h.record_evidence(bash("six"), False)
    last = at_hub.reports[-1]
    assert (
        last["seen"] - last["accepted"] - last["waiting"] == 1
    )  # counted: the hub sees that one is missing


def test_what_was_set_aside_is_bounded(h):
    box = h.Outbox("tok-abc")
    box.file([], [f"x{i}" for i in range(500)])
    (aside,) = (h.state / "evidence").glob("*.refused.jsonl")
    assert aside.read_text().splitlines()[-1] == "x499"
    assert len(aside.read_text().splitlines()) == h.EVIDENCE_REFUSED_MAX


def test_a_box_that_grows_past_its_limit_drops_the_oldest_and_says_so(h, at_hub, monkeypatch):
    monkeypatch.setattr(h, "EVIDENCE_FILE_MAX", 20_000)
    at_hub.status = 0
    for i in range(60):
        h.record_evidence(bash(f"t{i} " + "k " * 200), False)
    assert "its" in said(h) and "oldest dropped" in said(h)
    at_hub.status = None
    h.record_evidence(bash("last"), False)
    assert at_hub.cmds[-1] == "last" and at_hub.cmds[-2].startswith("t59")
    first = at_hub.reports[0]
    assert first["seen"] - first["accepted"] - first["waiting"] == 61 - len(at_hub.cmds)


# ---- killed hooks, damaged files ----------------------------------------------------------------------------------------------
@pytest.mark.parametrize("where", ["before the send", "while filing"])
def test_a_killed_hook_leaves_everything_for_the_next(h, at_hub, monkeypatch, where):
    """The hook has 5 s. SystemExit stands for the kill: nothing after it runs."""
    (h.state / "jobs-s-1.jsonl").write_text(json.dumps({**JOB, "started": time.time()}) + "\n")

    def killed(*_a, **_k):
        raise SystemExit(137)

    with monkeypatch.context() as m:
        m.setattr(h, "call", killed) if where == "before the send" else m.setattr(
            h.Outbox, "file", killed
        )
        with pytest.raises(SystemExit):
            h.record_evidence({**bash("git status"), "hook_event_name": "PreToolUse"}, False)
    h.record_evidence(bash("git log"), False)
    assert "pytest -q good" in at_hub.cmds
    assert not list(h.state.glob("jobs-*"))


def test_killed_after_the_hub_took_them_the_rows_go_again_and_the_hub_keeps_them_once(
    h, at_hub, monkeypatch
):
    def killed(*_a, **_k):
        raise SystemExit(137)

    with monkeypatch.context() as m:
        m.setattr(h.Outbox, "_done", killed)
        with pytest.raises(SystemExit):
            h.record_evidence(bash("pytest -q x"), False)
    h.record_evidence(bash("git log"), False)
    assert at_hub.cmds == ["pytest -q x", "pytest -q x", "git log"]
    assert at_hub.rows[0] == at_hub.rows[1]  # the same row: the same id at the hub


def test_an_odd_line_costs_no_neighbour_anywhere(h, at_hub):
    good = json.dumps({**JOB, "started": time.time()})
    (h.state / "jobs-s-1.jsonl").write_text(f'{{"cmd": "x"}}\nnot json\n[1]\n{good}\n')
    box = h.Outbox("tok-abc")
    box.rows.write_text('{"cut\n' + json.dumps({"cmd": "earlier"}) + '\n{"half')
    h.record_evidence(bash("git status"), False)
    assert at_hub.cmds == ["earlier", "git status", "pytest -q good"]
    assert "4 result(s)" not in said(h) and said(h).count("set aside") == 2
    h.record_evidence(bash("git log"), False)
    assert waiting(h) == ""


@pytest.mark.parametrize("junk", ["[1]", "not json", '{"seen": "x"}', '{"sessions": 3}'])
def test_unusable_counters_never_stop_the_reports(h, at_hub, junk):
    box = h.Outbox("tok-abc")
    h.write_private(box.state_file, junk)
    for i in range(3):
        h.record_evidence(bash(f"pytest -q {i}"), False)
    assert at_hub.cmds == [f"pytest -q {i}" for i in range(3)]


def test_a_result_that_cannot_be_written_down_goes_out_at_once_with_the_reason(
    h, at_hub, monkeypatch
):
    def full(*_a, **_k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(h.Outbox, "_append", full)
    h.record_evidence(bash("pytest -q x"), False)
    assert at_hub.cmds == ["pytest -q x"] and "write: OSError" in at_hub.reports[-1]["trouble"]


def test_without_a_usable_folder_the_result_goes_straight_to_the_hub(h, at_hub):
    (h.state / "evidence").write_text("a file where the folder should be")
    h.record_evidence(bash("pytest -q x"), False)
    assert at_hub.cmds == ["pytest -q x"] and at_hub.reports[-1]["trouble"].startswith("folder: ")
    at_hub.status = 0
    h.record_evidence(bash("pytest -q y"), False)
    assert "1 result(s) lost" in said(h)


def test_a_part_that_fails_is_said_at_the_hub_and_costs_the_others_nothing(h, at_hub, monkeypatch):
    def broken(*_a, **_k):
        raise json.JSONDecodeError("as on 2 Dec", "", 0)

    monkeypatch.setattr(h, "_gather", broken)
    for i in range(3):
        h.record_evidence(bash(f"pytest -q {i}"), False)
    assert at_hub.cmds == ["pytest -q 0", "pytest -q 1", "pytest -q 2"]
    assert [r["trouble"] for r in at_hub.reports].count(
        "gather: JSONDecodeError"
    ) == 1  # not each time
    assert "evidence gather: JSONDecodeError" in said(h)


# ---- jobs of another session id -------------------------------------------------------------------------------------------------
def test_a_job_that_ends_after_a_clear_is_reported(h, at_hub):
    launch = bash("agent-job test -- make check")
    launch["tool_input"]["run_in_background"] = True
    h.record_evidence(launch, False)
    h.record_evidence({**bash("git status"), "session_id": "s-2"}, False)  # /clear: a new id
    (h.state / "jobs-s-1.jsonl").write_text(json.dumps({**JOB, "started": time.time()}) + "\n")
    h.record_evidence({**bash(""), "session_id": "s-2", "hook_event_name": "PreToolUse"}, False)
    assert at_hub.cmds[-1] == "pytest -q good" and at_hub.rows[-1]["session"] == "s-1"


def test_another_agents_jobs_are_left_alone(h, at_hub):
    path = h.state / "jobs-s-9.jsonl"
    path.write_text(json.dumps({**JOB, "started": time.time()}) + "\n")
    h.record_evidence(bash("git status"), False)
    assert at_hub.cmds == ["git status"] and path.exists()


def test_a_new_token_of_the_same_agent_sends_what_the_old_one_could_not(h, at_hub, monkeypatch):
    at_hub.status = 401
    h.record_evidence(bash("pytest -q x"), False)
    at_hub.status = None
    monkeypatch.setenv("HUB_TOKEN", "tok-new")
    later = time.time() + 400
    monkeypatch.setattr(h.time, "time", lambda: later)
    h.record_evidence(bash("git status"), False)
    assert at_hub.cmds == ["pytest -q x", "git status"]


# ---- other versions beside this one, and what nobody will send --------------------------------------------------------------------
def _version(tmp_path, commit: str):
    src = subprocess.run(["git", "show", f"{commit}:{HOOK.relative_to(ROOT)}"], cwd=ROOT, capture_output=True, text=True)  # fmt: skip
    if src.returncode:
        pytest.skip(f"no {commit} in this clone")
    p = tmp_path / "old_hook.py"
    p.write_text(src.stdout)
    spec = importlib.util.spec_from_file_location("old_hook", p)
    assert spec and spec.loader
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _spool(h, *entries: tuple[str, str]) -> Path:
    path = h.state / "evidence-spool.jsonl"
    lines = [
        json.dumps({"who": h.hashlib.sha256(t.encode()).hexdigest()[:16], "row": {"cmd": c}})
        for t, c in entries
    ]
    h.write_private(path, "".join(x + "\n" for x in lines))
    return path


def test_rows_an_older_version_left_are_sent_and_the_others_stay_for_theirs(h, at_hub):
    shared = _spool(h, ("tok-abc", "mine"), ("tok-old", "theirs"))
    h.record_evidence(bash("git status"), False)
    assert sorted(at_hub.cmds) == ["git status", "mine"]
    assert "theirs" in shared.read_text() and "mine" not in shared.read_text()


@pytest.mark.parametrize("commit", ["61f504ee", "f02c5ce3"])  # 0.2.16, 0.2.17
def test_an_older_version_beside_this_one_is_not_silenced(h, at_hub, tmp_path, monkeypatch, commit):
    """0.2.16 reads the shared file to 64 KiB only: larger, and it never reports again."""
    shared = _spool(h, *[("tok-gone", "k" * 900)] * 100)
    assert shared.stat().st_size > 65536
    at_hub.status = 0
    for i in range(60):
        h.record_evidence(bash(f"t{i} " + "k " * 400), False)
    old = _version(tmp_path, commit)
    theirs = Hub(old, monkeypatch)
    monkeypatch.setenv("HUB_TOKEN", "tok-old")
    old.record_evidence(bash("pytest -q old"), False)
    assert [r["cmd"] for r in theirs.rows] == ["pytest -q old"]


def age(path: Path, days: int) -> None:
    at = time.time() - days * 86400
    os.utime(path, (at, at))


def test_the_rows_of_a_gone_agent_block_nobody_and_go_after_two_weeks(h, at_hub):
    _spool(h, *[("tok-gone", "k" * 900)] * 100)
    h.record_evidence(bash("git status"), False)
    (theirs,) = [p for p in (h.state / "evidence").glob("token-*.jsonl")]
    left = h.state / "jobs-gone.jsonl"
    left.write_text("{}\n")
    for p in (theirs, left):
        age(p, 15)
    age(h.state / "evidence" / "pruned", 2)
    h.record_evidence(bash("git log"), False)
    assert not theirs.exists() and not left.exists()
    assert "100 result(s)" in said(h) and "1 result(s) in jobs-gone.jsonl" in said(h)
    assert at_hub.cmds == ["git status", "git log"]


# ---- real processes ----------------------------------------------------------------------------------------------------------------
def _run_hooks(state: Path, home: Path, url: str, agents: list[str], each: int) -> None:
    kids = []
    for i in range(each):
        for a in agents:
            env = {"PATH": os.environ["PATH"], "HOME": str(home), "HUB_SESSION_DIR": str(state), "HUB_TOKEN": f"tok-{a}",
                   "AGENT_TEAM_AGENT": a, "HUB_URL": url}  # fmt: skip
            p = subprocess.Popen([sys.executable, str(HOOK), "member-evidence"], stdin=subprocess.PIPE, env=env, text=True)  # fmt: skip
            kids.append((p, json.dumps(bash(f"pytest -q {a}-{i}", session_id=f"s-{a}"))))
    for p, data in kids:
        assert p.stdin
        p.stdin.write(data)
        p.stdin.close()
    assert [p.wait(60) for p, _ in kids] == [0] * len(kids)


def test_hooks_that_run_at_the_same_moment_lose_nothing(h, tmp_path):
    """Two agents of one machine, three commands at once each: first with the hub away, then with it back."""
    agents = ["a-1", "a-2"]
    _run_hooks(h.state, tmp_path, "http://127.0.0.1:9", agents, 3)
    want = {f"pytest -q {a}-{i}" for a in agents for i in range(3)}
    boxes = {json.loads(x)["cmd"] for x in waiting(h).splitlines()}
    assert boxes == want, said(h)


def test_the_real_hook_sends_over_http_and_empties_its_box(h, tmp_path):
    got: list[dict] = []

    class Fake(http.server.BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            got.append(body)
            out = json.dumps({"kept": len(body["rows"]), "skipped": []}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *a):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Fake)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        _run_hooks(h.state, tmp_path, f"http://127.0.0.1:{server.server_port}", ["a-1"], 3)
        _run_hooks(h.state, tmp_path, f"http://127.0.0.1:{server.server_port}", ["a-1"], 1)
    finally:
        server.shutdown()
    cmds = {r["cmd"] for b in got for r in b["rows"]}
    assert cmds == {f"pytest -q a-1-{i}" for i in range(3)} and waiting(h) == "", said(h)
    assert got[-1]["recorder"]["version"] == h.VERSION


# ---- what the ledger is told ---------------------------------------------------------------------------------------------------------
@pytest.mark.guard
def test_the_version_is_the_plugins(h):
    manifest = json.loads((HOOK.parents[1] / ".claude-plugin" / "plugin.json").read_text())
    assert manifest["version"] == h.VERSION


def test_only_commands_and_edits_are_counted_reading_is_not(h, at_hub):
    for tool in ("Read", "Grep", "mcp__hub__read_inbox"):
        h.record_evidence({**bash(""), "tool_name": tool}, False)
    assert at_hub.reports == []
    h.record_evidence(bash("ls"), False)
    assert at_hub.reports[-1]["seen"] == 1


def test_a_result_no_row_could_be_made_of_is_still_counted(h, at_hub, monkeypatch):
    def broken(*_a):
        raise TypeError

    with monkeypatch.context() as m:
        m.setattr(h, "evidence_row", broken)
        h.record_evidence(bash("pytest -q x"), False)
    h.record_evidence(bash("git status"), False)
    last = at_hub.reports[-1]
    assert last["seen"] - last["accepted"] - last["waiting"] == 1


def test_the_ledger_gets_the_quotes_and_what_narrows_every_run(h, at_hub, monkeypatch):
    h.record_evidence(bash('pytest -q && git commit -m "it\'s done"'), False)
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k one")
    h.record_evidence(bash("pytest -q"), False)
    assert at_hub.cmds == [
        'pytest -q && git commit -m "it\'s done"',
        "export PYTEST_ADDOPTS='-k one' ; pytest -q",
    ]


# ---- nothing is cut silently ------------------------------------------------------------------------------------------------------------
def test_a_file_larger_than_its_limit_is_never_read_in_part(h):
    p = h.state / "f"
    h.write_private(p, "x" * 70_000)
    with pytest.raises(h.TooLarge):
        h.read_private(p)
    assert len(h.read_private(p, 70_000) or "") == 70_000
    assert "too large to read: f, 70000 bytes" in said(h)


LOCK = {
    "key": "no_subagents",
    "value": True,
    "enforcement": "tools",
    "locked": False,
    "everyone": None,
}


def test_many_long_rules_still_block(h):
    """Over the old 64 KiB the cache came back cut, read as "no rules", and the gate opened."""
    long = [{**LOCK, "key": f"custom_{i}", "value": "v" * 400, "enforcement": "told"} for i in range(80)]  # fmt: skip
    rules = [*long, LOCK]
    h.rules_save("s-1", {"at": time.time(), "rules": rules, "shown_rules": rules})
    assert (h.state / "s-1.rules.json").stat().st_size > 65536
    assert h.gate_verdict(h.rules_cache("s-1"), "Agent", {}, "/tmp")


@pytest.mark.parametrize("damage", ["too large", "not json"])
def test_a_rules_cache_that_cannot_be_read_falls_back_to_the_agents_last_copy(
    h, monkeypatch, capsys, damage
):
    for key in ("AGENT_TEAM_AGENT", "HUB_TOKEN"):  # a plugin session: known by its record alone
        monkeypatch.delenv(key)
    monkeypatch.setattr(h, "proc_start", lambda pid: "")
    h.save_record("cc-one", "s-1")
    h.write_private(h.state / "agent-cc-one.rules.json", json.dumps({"rules": [LOCK]}))
    monkeypatch.setattr(h, "RULES_FILE_MAX", 5000)
    h.write_private(h.rules_path("s-1"), "x" * 6000 if damage == "too large" else "{cut")
    h.cmd_rules_gate({"session_id": "s-1", "tool_name": "Agent", "tool_input": {}, "cwd": "/tmp"})
    assert '"permissionDecision": "deny"' in capsys.readouterr().out


def test_a_rules_copy_too_large_to_read_back_never_replaces_the_good_one(h, monkeypatch):
    h.rules_save("s-1", {"rules": [LOCK]})
    monkeypatch.setattr(h, "RULES_FILE_MAX", 5000)
    h.rules_save("s-1", {"rules": [LOCK], "text": "x" * 6000})
    assert h.rules_cache("s-1") == {"rules": [LOCK]} and "the last copy stays" in said(h)


# ---- what must never hold a session up, silence it or open the gate -------------------------------------------------------------------
def _slow_git(h, monkeypatch, seconds: float) -> list[str]:
    """A tree where git takes this long, on a clock of the test's own. -> the folders git was asked about"""
    asked: list[str] = []
    clock = [1000.0]

    def git_out(folder: str, *_args: str) -> str:
        asked.append(folder)
        clock[0] += seconds
        return f"{folder}\nabc" if "HEAD" in _args else ""

    monkeypatch.setattr(h, "_git_out", git_out)
    monkeypatch.setattr(h.time, "monotonic", lambda: clock[0])
    return asked


def test_many_finished_jobs_in_a_slow_tree_never_jam_the_session(h, at_hub, monkeypatch):
    """The hook has 5 s. All of them at once took longer, it was killed, and every later call of the session began with the same
    jobs again: 5 s before and after each tool, and nothing was ever recorded."""
    lines = [
        json.dumps({**JOB, "cmd": f"pytest -q j{i}", "started": time.time()}) for i in range(6)
    ]
    jobs = h.state / "jobs-s-1.jsonl"
    jobs.write_text("\n".join(lines) + "\n")
    asked = _slow_git(h, monkeypatch, 0.9)
    began = h.time.monotonic()
    h.record_evidence({**bash(""), "hook_event_name": "PreToolUse"}, False)
    assert h.time.monotonic() - began < 3 and len(asked) == 2  # one folder: asked about once
    assert at_hub.cmds == [f"pytest -q j{i}" for i in range(6)] and not list(h.state.glob("jobs-*"))


def test_finished_jobs_of_many_slow_trees_are_taken_a_few_at_a_time(h, at_hub, monkeypatch):
    lines = [json.dumps({**JOB, "cmd": f"pytest -q j{i}", "cwd": f"/t{i}", "started": time.time()}) for i in range(6)]  # fmt: skip
    (h.state / "jobs-s-1.jsonl").write_text("\n".join(lines) + "\nodd\n")
    _slow_git(h, monkeypatch, 0.9)
    for _ in range(8):
        began = h.time.monotonic()
        h.record_evidence({**bash(""), "hook_event_name": "PreToolUse"}, False)
        assert h.time.monotonic() - began < 4
    assert at_hub.cmds == [f"pytest -q j{i}" for i in range(6)]
    assert not list(h.state.glob("jobs-*")) and said(h).count("set aside") == 1


@pytest.mark.parametrize("before", [True, False])
def test_waits_that_add_up_end_before_claude_code_ends_the_hook(h, at_hub, monkeypatch, before):
    """Each wait has a limit, and together they came to more than the 5 s after which the hook is killed."""
    h.record_evidence(bash("git status"), False)
    _spool(h, ("tok-abc", "mine"))
    (h.state / "jobs-s-1.jsonl").write_text(json.dumps({**JOB, "started": time.time()}) + "\n")
    clock = [1000.0]
    monkeypatch.setattr(h.time, "monotonic", lambda: clock[0])

    def busy(_fd, seconds):
        clock[0] += seconds
        raise TimeoutError("lock")

    def slow(*_a, timeout=1.0, **_k):
        clock[0] += 1.0
        raise h.HubError(0)

    monkeypatch.setattr(h, "flock_within", busy)
    monkeypatch.setattr(h, "call", slow)
    event = "PreToolUse" if before else "PostToolUse"
    h.record_evidence({**bash("pytest -q x"), "hook_event_name": event}, False)
    assert clock[0] - 1000 <= 4.5
    assert "pytest -q x" not in waiting(h)
    assert before or "1 result(s) lost" in said(h)  # neither written down nor sent: said


def test_a_hand_over_a_killed_hook_left_is_finished_though_the_file_holds_only_others(h, at_hub):
    mine = _spool(h, ("tok-abc", "mine"))
    mine.rename(mine.with_name(mine.name + ".taken"))
    _spool(h, ("tok-gone", "theirs"))
    h.record_evidence(bash("git status"), False)
    assert sorted(at_hub.cmds) == ["git status", "mine"]
    assert "theirs" in _spool_text(h) and not mine.with_name(mine.name + ".taken").exists()


def _spool_text(h) -> str:
    return (h.state / "evidence-spool.jsonl").read_text()


@pytest.mark.parametrize("until", ["a year ahead", "Infinity"])
def test_a_clock_that_was_ahead_does_not_silence_the_recorder(h, at_hub, until):
    box = h.Outbox("tok-abc")
    at = time.time() + 365 * 86400 if until == "a year ahead" else float("inf")
    h.write_private(box.state_file, json.dumps({"pause": at, "down": at, "sessions": {"s-1": at}}))
    os.utime(h.state / "evidence", None)
    (h.state / "evidence" / "pruned").touch()
    os.utime(h.state / "evidence" / "pruned", (time.time() + 9e7, time.time() + 9e7))
    h.record_evidence(bash("pytest -q x"), False)
    assert at_hub.cmds == ["pytest -q x"]
    assert (h.state / "evidence" / "pruned").stat().st_mtime < time.time() + 60


@pytest.mark.parametrize("answer", [None, [], "ok", {}])
def test_only_the_hubs_own_yes_takes_a_result_off_the_machine(h, monkeypatch, answer):
    monkeypatch.setattr(h, "call", lambda *a, **k: answer)
    h.record_evidence(bash("pytest -q x"), False)
    assert "pytest -q x" in waiting(h) and "not the hub's answer" in said(h)


@pytest.mark.parametrize(
    "answer", [b"nonsense\r\n\r\n", b"HTTP/1.1 200 OK\r\nContent-Length: 99\r\n\r\n{"]
)
def test_a_broken_answer_is_no_answer(h, monkeypatch, answer):
    class Odd(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.wfile.write(answer)

        def log_message(self, *a):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Odd)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("HUB_URL", f"http://127.0.0.1:{server.server_port}")
    try:
        with pytest.raises(h.HubError) as e:
            h.call("GET", "/v1/x", "tok")
        assert e.value.status == 0
    finally:
        server.shutdown()


def test_a_failed_command_is_never_written_down_as_passed(h, at_hub):
    """The harness says "Exit code N" first; without it the first words of that shape may be the command's own output."""
    for error in ("Error: the wrapper says exit code 0 but the call failed", "Exit code 0"):
        h.record_evidence({**bash("pytest -q"), "error": error}, True)
    h.record_evidence({**bash("pytest -q"), "error": "Exit code 7\nexit code 0"}, True)
    assert [r["exit"] for r in at_hub.rows] == [1, 1, 7]


def test_what_is_set_aside_holds_no_credential(h, at_hub):
    odd = {
        "cmd": "deploy --token ghp_abcdefghij0123456789",
        "exit": "?",
    }  # agent-job writes the command as it was given
    (h.state / "jobs-s-1.jsonl").write_text(json.dumps(odd) + "\n")
    h.record_evidence(bash("git status"), False)
    (aside,) = (h.state / "evidence").glob("*.refused.jsonl")
    assert "deploy" in aside.read_text() and "ghp_" not in aside.read_text()
    assert aside.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("command", [
    "sshpass -p hunter2 ssh x", "sshpass -phunter2 ssh x", "echo hunter2 | docker login -u me --password-stdin",
    "printf '%s' 'hunter2' | gh auth login --with-token",
])  # fmt: skip
def test_a_password_given_in_other_ways_is_masked_too(h, command):
    got = h.evidence_command(command)
    assert "hunter2" not in got and "[redacted]" in got


def test_a_full_disk_leaves_no_litter(h, monkeypatch):
    class Full:
        def __init__(self, f):
            self.f = f

        def __enter__(self):
            return self

        def __exit__(self, *_):
            self.f.close()

        def write(self, _text):
            raise OSError(28, "No space left on device")

    real = os.fdopen
    monkeypatch.setattr(h.os, "fdopen", lambda fd, *a, **k: Full(real(fd, *a, **k)))
    with pytest.raises(OSError):
        h.write_private(h.state / "x", "text")
    assert not list(h.state.glob("x*"))


GOOD = {"rules": [LOCK], "hash": "h", "shown": "h"}


@pytest.mark.parametrize("copy", [
    {**GOOD, "at": "x"}, {**GOOD, "at": []}, {**GOOD, "rules": "abc"}, {**GOOD, "rules": [1]}, {**GOOD, "rules": None},
    {**GOOD, "rules": {"a": 1}}, {**GOOD, "rules": [{"value": True}]}, "[" * 100_000,
])  # fmt: skip
@pytest.mark.parametrize("hub_up", [True, False])
def test_a_rules_copy_of_another_shape_never_opens_the_gate(h, monkeypatch, capsys, copy, hub_up):
    """Valid JSON that is no rules file: the gate crashed over it, and a crash lets the tool through."""
    text = copy if isinstance(copy, str) else json.dumps(copy)
    h.write_private(h.rules_path("s-1"), text)
    h.write_private(h.state / f"agent-{ME}.rules.json", json.dumps(GOOD) if not hub_up else text)

    def asked(sid, token, timeout, cwd=""):
        cache = h.rules_cache(sid)
        return {**cache, **GOOD} if hub_up else cache

    monkeypatch.setattr(h, "rules_refresh", asked)
    data = {"session_id": "s-1", "tool_name": "Agent", "tool_input": {}, "cwd": "/tmp"}
    monkeypatch.setattr(h, "read_input", lambda: data)
    assert h.main(["hub_hook.py", "rules-gate"]) == 0
    assert '"permissionDecision": "deny"' in capsys.readouterr().out, said(h)


def test_a_clock_that_was_ahead_does_not_freeze_the_rules(h, monkeypatch, capsys):
    h.rules_save("s-1", {"at": time.time() + 9e7, "rules": []})
    monkeypatch.setattr(h, "rules_refresh", lambda *a, **k: GOOD)
    h.cmd_rules_gate({"session_id": "s-1", "tool_name": "Agent", "tool_input": {}, "cwd": "/tmp"})
    assert '"permissionDecision": "deny"' in capsys.readouterr().out


@pytest.mark.guard
def test_the_hook_stays_within_python_3_9():
    """`python3` on a Mac is Apple's 3.9 wherever Homebrew's is not on the path (launchd, an app started from the Dock)."""
    out = subprocess.run(
        [sys.executable, "-m", "ruff", "check", "--isolated", "--target-version", "py39", "--select", "F", str(HOOK),
         str(ROOT / "hub_teams/assets/hub_card.py")], capture_output=True, text=True,
    )  # fmt: skip
    assert out.returncode == 0, out.stdout
    source = HOOK.read_text() + (ROOT / "hub_teams/assets/hub_card.py").read_text()
    for newer in ("strict=", "datetime.UTC", "tomllib", "itertools.pairwise", "except*"):
        assert newer not in source, newer


def test_a_slow_tree_does_not_keep_a_members_results_at_home(h, at_hub, monkeypatch):
    """A team member's hook runs only after a tool: git may use up most of its time each time, and the hub must hear all the same."""
    _slow_git(h, monkeypatch, 0.95)
    for i in range(3):
        h.record_evidence(bash(f"pytest -q {i}"), False)
        assert at_hub.cmds[-1] == f"pytest -q {i}"
