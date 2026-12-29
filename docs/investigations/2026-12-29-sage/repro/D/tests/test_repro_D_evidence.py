# ruff: noqa: F811
"""Investigator D, item 3. Each test states what SHOULD hold; a FAILED line is a variant that main does not cover."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hub.gates import evidence
from hub.gates import service as gates
from tests.delivery.conftest import hub  # noqa: F401
from tests.gates.test_fields_and_admissions import hook

ROOT = Path(__file__).parents[1]
HOOK = ROOT / "integrations/claude-code/plugin/scripts/hub_hook.py"
R, TASK, HEAD = "kg2-engineer-2", "01CARD", "c" * 40


@pytest.fixture
def h(tmp_path, monkeypatch):
    m = hook()
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    monkeypatch.setenv("HUB_SESSION_DIR", str(state))
    monkeypatch.setenv("HUB_TOKEN", "tok-abc")
    monkeypatch.setenv("AGENT_TEAM_AGENT", R)
    m.state = state
    return m


def bash(cmd: str, cwd: str = "/tmp", **more) -> dict:
    return {"hook_event_name": "PostToolUse", "tool_name": "Bash", "session_id": "s-1", "cwd": cwd,
            "tool_input": {"command": cmd}, **more}  # fmt: skip


def answering(h, monkeypatch, status: int | None):
    sent: list[dict] = []

    def call(_m, _p, _t, body=None, timeout=4.0):
        if status is not None:
            raise h.HubError(status)
        sent.extend(body["rows"])

    monkeypatch.setattr(h, "call", call)
    return sent


# ---- the fix itself, and the old plugin beside the new one ------------------------------------------------------------------
def _old_hook(tmp_path):
    """0.2.16 (61f504ee, the parent of the fix), as a session that has not reloaded its plugin still runs it."""
    src = subprocess.run(["git", "show", "61f504ee:integrations/claude-code/plugin/scripts/hub_hook.py"],
                         cwd=ROOT, capture_output=True, text=True, check=True).stdout  # fmt: skip
    import importlib.util

    p = tmp_path / "old_hook.py"
    p.write_text(src)
    spec = importlib.util.spec_from_file_location("old_hook", p)
    assert spec and spec.loader
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_the_2_dec_fault_on_the_old_version_and_the_fix_on_main(h, tmp_path, monkeypatch):
    """CONTROL (passes): the old hook sends nothing, for good; main sends."""
    old = _old_hook(tmp_path)
    full = "".join(json.dumps({"who": "gone", "row": {"cmd": "x" * 900, "n": i}}) + "\n" for i in range(100))
    h.write_private(h.state / "evidence-spool.jsonl", full)
    sent_old = answering(old, monkeypatch, None)
    for i in range(5):
        old.record_evidence(bash(f"pytest -q a{i}"), False)
    assert sent_old == [] and (h.state / "evidence-spool.jsonl").read_text() == full
    assert "evidence: JSONDecodeError" in (h.state / "hook.log").read_text()  # the only trace it left
    sent = answering(h, monkeypatch, None)
    h.record_evidence(bash("pytest -q b"), False)
    assert [r["cmd"] for r in sent] == ["pytest -q b"]


def test_a_session_on_the_old_plugin_is_not_silenced_by_the_spool_the_new_one_keeps(h, tmp_path, monkeypatch):
    """Both share one spool per machine. The new version keeps up to 200 rows (over 64 KiB) on purpose."""
    answering(h, monkeypatch, 0)  # the hub is away
    for who in range(4):  # four agents of this machine, on the new version
        monkeypatch.setenv("HUB_TOKEN", f"tok-{who}")
        for i in range(30):
            h.record_evidence(bash(f"pytest -q tests/{who}/{i}.py " + "k" * 700), False)
    assert (h.state / "evidence-spool.jsonl").stat().st_size > 65536
    old = _old_hook(tmp_path)
    monkeypatch.setenv("HUB_TOKEN", "tok-old")
    sent = answering(old, monkeypatch, None)
    old.record_evidence(bash("pytest -q old"), False)
    assert [r["cmd"] for r in sent] == ["pytest -q old"]


# ---- other ways a finished run never reaches the ledger ----------------------------------------------------------------------
def test_a_longer_outage_loses_no_run(h, monkeypatch):
    answering(h, monkeypatch, 0)
    for i in range(70):
        h.record_evidence(bash(f"pytest -q t{i}"), False)
    sent = answering(h, monkeypatch, None)
    h.record_evidence(bash("git status"), False)
    got = [r["cmd"] for r in sent]
    lost = [f"pytest -q t{i}" for i in range(70) if f"pytest -q t{i}" not in got]
    log = (h.state / "hook.log").read_text() if (h.state / "hook.log").exists() else ""
    assert not lost or "drop" in log, f"{len(lost)} runs dropped, hook.log says {log!r}"


@pytest.mark.parametrize("status", [401, 403, 413, 422, 429])
def test_a_refused_report_is_kept_or_at_least_logged(h, monkeypatch, status):
    answering(h, monkeypatch, status)
    h.record_evidence(bash("pytest -q x"), False)
    spool = h.state / "evidence-spool.jsonl"
    log = (h.state / "hook.log").read_text() if (h.state / "hook.log").exists() else ""
    assert (spool.exists() and "pytest -q x" in spool.read_text()) or "evidence" in log


def test_one_404_does_not_switch_recording_off_for_the_whole_machine(h, monkeypatch):
    """A hub mid-deploy, a proxy or a wrong HUB_URL in ONE session answers 404 once."""
    answering(h, monkeypatch, 404)
    h.record_evidence(bash("git status"), False)
    monkeypatch.setenv("HUB_TOKEN", "tok-another-agent")
    sent = answering(h, monkeypatch, None)
    h.record_evidence(bash("pytest -q real"), False)
    spool = h.state / "evidence-spool.jsonl"
    kept = spool.read_text() if spool.exists() else ""
    assert "pytest -q real" in str(sent) + kept


def test_one_odd_job_row_does_not_take_the_others_with_it(h, monkeypatch):
    sent = answering(h, monkeypatch, None)
    good = {"cmd": "pytest -q good", "exit": 0, "cwd": "/tmp", "started": time.time()}
    (h.state / "jobs-s-1.jsonl").write_text(json.dumps(good) + "\n" + json.dumps({"cmd": "x"}) + "\n")
    h.record_evidence(bash("git status"), False)
    h.record_evidence(bash("git status"), False)
    assert "pytest -q good" in [r["cmd"] for r in sent]


def test_a_hook_killed_before_it_sent_leaves_the_job_rows_for_the_next(h, monkeypatch):
    """The hook has 5 s. Killed after it took the jobs file and before the POST, the exit is gone."""
    good = {"cmd": "pytest -q good", "exit": 0, "cwd": "/tmp", "started": time.time()}
    (h.state / "jobs-s-1.jsonl").write_text(json.dumps(good) + "\n")

    def killed(*_a, **_k):
        raise SystemExit(137)  # as SIGKILL: nothing after it runs

    monkeypatch.setattr(h, "call", killed)
    with pytest.raises(SystemExit):
        h.record_evidence(bash("git status"), False)
    sent = answering(h, monkeypatch, None)
    h.record_evidence(bash("git status"), False)
    assert "pytest -q good" in [r["cmd"] for r in sent]


def test_agents_of_one_machine_do_not_overwrite_each_others_rows(tmp_path):
    """Real processes: 12 agents, the hub away, each reports one run at the same moment into the one shared spool."""
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    kids = []
    for i in range(12):
        env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "HUB_SESSION_DIR": str(state), "HUB_TOKEN": f"tok-{i}",
               "AGENT_TEAM_AGENT": f"a-{i}", "HUB_URL": "http://127.0.0.1:9"}  # fmt: skip
        p = subprocess.Popen([sys.executable, str(HOOK), "member-evidence"], stdin=subprocess.PIPE, env=env, text=True)
        kids.append((p, json.dumps({**bash(f"pytest -q agent{i}"), "session_id": f"s-{i}"})))
    for p, data in kids:
        assert p.stdin
        p.stdin.write(data)
        p.stdin.close()
    for p, _ in kids:
        p.wait(30)
    spool = state / "evidence-spool.jsonl"
    kept = spool.read_text() if spool.exists() else ""
    lost = [i for i in range(12) if f"pytest -q agent{i}\"" not in kept]
    log = (state / "hook.log").read_text() if (state / "hook.log").exists() else ""
    assert not lost, f"lost {len(lost)} of 12; hook.log: {log[-400:]!r}"


# ---- the hub's side: who can tell "not run" from "not recorded"? ---------------------------------------------------------------
@pytest.fixture
def on(hub, monkeypatch):
    monkeypatch.setattr(gates, "ON", True)
    return hub


def iso(dt: datetime) -> str:
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


async def _asked(hub, at: datetime):
    async with hub.db.write() as c:
        await c.execute("INSERT INTO card_commits(sha, task_id, at) VALUES (?,?,'t')", (HEAD, TASK))
        await c.execute("INSERT INTO card_reviews(task_id, reviewer_id, requested_at) VALUES (?,?,?)", (TASK, R, iso(at)))  # fmt: skip


async def test_no_recorder_reads_differently_from_a_run_that_was_made_up(on):
    """A cloud reviewer (Duet: no plugin) or a dead recorder has no rows at all; a made-up line has rows, but not that one."""
    now = datetime.now(UTC)
    await _asked(on, now - timedelta(minutes=5))
    silent = await evidence.rerun(on.db, R, TASK, "ran: make check => 0")
    await evidence.add(on.db, R, [{"kind": "cmd", "cmd": "git status", "exit": 0, "at": iso(now), "head": HEAD}])
    lied = await evidence.rerun(on.db, R, TASK, "ran: make check => 0")
    assert silent != lied, f"both say: {silent}"


async def test_a_reviewers_clock_behind_the_hubs_does_not_hide_its_run(on):
    now = datetime.now(UTC)
    await _asked(on, now - timedelta(seconds=60))
    late = iso(now - timedelta(seconds=90))  # really run 5 s ago on a machine whose clock is 85 s behind
    await evidence.add(on.db, R, [{"kind": "cmd", "cmd": "pytest -q", "exit": 0, "at": late, "head": HEAD}])
    assert await evidence.rerun(on.db, R, TASK, "ran: pytest -q => 0") == ""


# ---- commands that really ran the check -----------------------------------------------------------------------------------------
WANT = "pytest -q tests/x"
RAN = [
    "uv run --frozen pytest -q tests/x",
    "uv run --with foo pytest -q tests/x",
    "uv run --directory /w pytest -q tests/x",
    "uv run --project /w pytest -q tests/x",
    "sh -c 'pytest -q tests/x'",
    "sh -ec 'pytest -q tests/x'",
    "bash -euo pipefail -c 'pytest -q tests/x'",
    "dash -c 'pytest -q tests/x'",
    "fish -c 'pytest -q tests/x'",
    "eval 'pytest -q tests/x'",
    "(pytest -q tests/x)",
    "( cd /w && pytest -q tests/x )",
    "{ pytest -q tests/x; }",
    "if pytest -q tests/x; then echo ok; else exit 1; fi",
    "set -o pipefail; pytest -q tests/x | tail -5",
    "pytest -q tests/x 2>&1 | tail -5; exit ${PIPESTATUS[0]}",
    "pytest tests/x -q",
    "poetry run pytest -q tests/x",
    "pytest -q ./tests/x",
    "timeout -k 5 60 pytest -q tests/x",
    "timeout --signal=KILL 60 pytest -q tests/x",
    "nice -10 pytest -q tests/x",
    "caffeinate -i pytest -q tests/x",
    "ssh mini 'cd /w && pytest -q tests/x'",
    "docker compose run --rm t pytest -q tests/x",
    "agent-job test --urgent -- pytest -q tests/x",
    "agent-job test --urgent --what x -- pytest -q tests/x",
    "agent-job test --what x -- pytest -q tests/x",
    "/r/.agent-team/bin/agent-job test -- bash -lc 'cd /w && uv run pytest -q tests/x'",
    "pytest -q tests/x && git status # done",
]


@pytest.mark.parametrize("command", RAN)
def test_a_run_with_a_true_exit_counts(command):
    assert evidence.ran(command, WANT)


# ---- the same reader cut (64 KiB) elsewhere, and a changed session id --------------------------------------------------------------
def test_a_large_rules_cache_still_blocks(h):
    """rules_cache reads with the same default limit. A cut file reads as "no rules known", and the gate opens."""
    long = [{"key": f"custom_{i}", "value": "v" * 400, "enforcement": "told", "locked": False, "everyone": None} for i in range(80)]
    lock = {"key": "no_subagents", "value": True, "enforcement": "tools", "locked": False, "everyone": None}
    small = {"at": time.time(), "rules": [lock]}
    h.rules_save("s-1", small)
    assert h.gate_verdict(h.rules_cache("s-1"), "Agent", {}, "/tmp")  # CONTROL: it blocks
    h.rules_save("s-1", {**small, "rules": [lock, *long], "shown_rules": [lock, *long]})
    size = (h.state / "s-1.rules.json").stat().st_size
    assert h.gate_verdict(h.rules_cache("s-1"), "Agent", {}, "/tmp"), f"cache of {size} bytes read as empty"


def test_a_job_that_ends_after_a_clear_is_still_reported(h, monkeypatch):
    """/clear (the managed `rotate` compaction) gives a new session id; the job's result is filed under the old one."""
    sent = answering(h, monkeypatch, None)
    good = {"cmd": "make check", "exit": 0, "cwd": "/tmp", "started": time.time()}
    (h.state / "jobs-s-1.jsonl").write_text(json.dumps(good) + "\n")
    h.record_evidence({**bash("git status"), "session_id": "s-2"}, False)
    assert "make check" in [r["cmd"] for r in sent]
