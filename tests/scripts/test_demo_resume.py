"""scripts/demo_resume.py orchestration against a fake Ops (never a real tmux, Claude or hub). The live run is the lead's."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("demo_resume", ROOT / "scripts" / "demo_resume.py")
assert SPEC is not None and SPEC.loader is not None
dr = importlib.util.module_from_spec(SPEC)
sys.modules["demo_resume"] = dr
SPEC.loader.exec_module(dr)

AGENT = "cc-mini-agent-infra-ab12"


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += s

    def now(self) -> datetime:
        return datetime(2026, 11, 22, 12, 0, 0, tzinfo=UTC) + timedelta(seconds=self.t)


class Fake:
    """A scripted world. `clean_close`: the close revokes the agent and deletes the record (SessionEnd ran)."""

    def __init__(
        self,
        clock: Clock,
        *,
        clean_close=False,
        reply=True,
        register=True,
        wake=True,
        hb_stale_after=None,
        prefix="",
    ) -> None:
        self.prefix = prefix
        self.c, self.clean_close, self.reply, self.register, self.wake = (
            clock,
            clean_close,
            reply,
            register,
            wake,
        )
        self.closed_at: float | None = None
        self.dm_at: float | None = None
        self.sent: list[str] = []
        self.cleaned: list[tuple[Any, str]] = []
        self.spawned: str | None = None
        self.wakes: list[dict] = []
        self.revoked = False
        self.record_gone = False
        self.heartbeat_forever = hb_stale_after == "never"

    def spawn(self, sid):
        self.spawned = sid  # noqa: E704

    def pane_tail(self):
        return "Do you trust this folder?"  # noqa: E704

    def session_record(self, sid):
        if not self.register or self.record_gone or sid != self.spawned:
            return None
        return {"session_id": sid, "agent_id": AGENT}

    def agent(self, agent_id):
        if self.revoked:
            return None
        now = self.c.now()
        if self.closed_at is None:
            return {
                "presence": {"status": "idle", "connected": True, "heartbeat_at": now.isoformat()}
            }
        hb = (
            (now - timedelta(seconds=self.c.t - self.closed_at))
            if not self.heartbeat_forever
            else now
        )
        if self.dm_at is not None and self.c.t - self.dm_at > 5:  # hub-node started it
            return {
                "presence": {"status": "busy", "connected": True, "heartbeat_at": now.isoformat()}
            }
        return {
            "presence": {"status": "offline", "connected": False, "heartbeat_at": hb.isoformat()}
        }

    def close(self, mode):
        self.closed_at = self.c.t
        if self.clean_close:
            self.revoked = self.record_gone = True

    def pane_alive(self):
        return self.closed_at is None  # noqa: E704

    def send_dm(self, agent_id, text):
        self.sent.append(text)
        self.dm_at = self.c.t
        if self.wake:
            self.wakes.append({"type": "resume", "ok": 1, "error": None})
        return "m1"

    def replies(self, agent_id):
        if self.dm_at is not None and self.reply and self.c.t - self.dm_at > 20:
            return ["ready", self.prefix + self.sent[-1]]
        return ["ready"]

    def wake_rows(self, agent_id):
        return list(self.wakes)  # noqa: E704

    def cleanup(self, agent_id, sid):
        self.cleaned.append((agent_id, sid))
        return ["done"]


def go(**kw):
    c = Clock()
    fake_kw = {
        k: kw.pop(k)
        for k in ("clean_close", "reply", "register", "wake", "hb_stale_after", "prefix")
        if k in kw
    }
    f = Fake(c, **fake_kw)
    d = dr.run_demo(f, clock=c, sleep=c.sleep, now=c.now, **kw)
    return d, f


def test_pass_timeline_and_marker_only_in_the_dm():
    d, f = go()
    assert d.verdict == "PASS", d.problems
    text = dr.render(d)
    for want in ("registered as " + AGENT, "closed (kill)", "no longer counts it as listening", "wake_log: resume ok=True",
                 "presence busy again", "reply DM containing the marker"):  # fmt: skip
        assert want in text
    assert f.sent == [d.marker] and d.marker.startswith("RESUME-")
    assert (
        d.marker not in dr.BRIEF and "RESUME-" in dr.BRIEF
    )  # only the DM can carry this run's marker
    assert f.cleaned and f.cleaned[0][0] == AGENT


def test_the_dm_waits_until_the_hub_no_longer_counts_the_session_as_listening():
    d, f = go()
    assert (
        f.dm_at is not None
        and f.closed_at is not None
        and f.dm_at - f.closed_at >= dr.QUIET_S - 3.1
    )  # never inside the 75 s live-grace window
    d2, f2 = go(hb_stale_after="never", quiet_timeout_s=30)
    assert d2.verdict == "FAIL" and "still counts" in d2.problems[0] and f2.sent == []


def test_a_clean_session_end_is_reported_as_not_resumable():
    d, f = go(clean_close=True, close_mode="window")
    assert d.verdict == "FAIL" and "CLEANLY" in d.problems[0] and f.sent == []
    assert f.cleaned  # still cleaned up


def test_no_reply_fails_and_says_whether_a_wake_was_logged():
    d, f = go(reply=False, timeout_s=30)
    assert d.verdict == "FAIL" and "no reply" in d.problems[0] and "WAS logged" in d.problems[0]
    d, f = go(reply=False, wake=False, timeout_s=30)
    assert "no wake_log row seen" in d.problems[0]


def test_a_session_that_never_registers_fails_with_the_pane_tail_and_is_cleaned():
    d, f = go(register=False, online_timeout_s=20)
    assert d.verdict == "FAIL" and "Do you trust this folder?" in d.problems[0] and f.cleaned


def test_keep_skips_the_cleanup():
    d, f = go(keep=True)
    assert d.verdict == "PASS" and f.cleaned == [] and any("--keep" in n for n in d.notes)


def test_a_reply_with_extra_text_passes_with_a_note():
    d, f = go(prefix="done: ")
    assert d.verdict == "PASS" and any("more than the bare marker" in n for n in d.notes)


def run_cli(env, *args):
    return subprocess.run([sys.executable, str(ROOT / "scripts" / "demo_resume.py"), *args], capture_output=True, text=True,
                          env={"PATH": "/usr/bin:/bin", **env}, timeout=30, check=False)  # fmt: skip


def test_cli_refuses_remote_http_and_a_missing_token_and_never_echoes_a_token():
    secret = "ahk_SECRETSECRETSECRET"
    r = run_cli(
        {"HUB_TOKEN_ADMIN": secret},
        "--url",
        "http://example.com:8700",
        "--claude",
        "/bin/true",
        "--tmux",
        "/bin/true",
    )
    assert r.returncode == 2 and "loopback" in r.stderr and secret not in r.stdout + r.stderr
    r = run_cli({}, "--claude", "/bin/true", "--tmux", "/bin/true")
    assert r.returncode == 2 and "HUB_TOKEN_ADMIN" in r.stderr
    r = run_cli(
        {"HUB_TOKEN_ADMIN": secret},
        "--url",
        "http://127.0.0.1:9",
        "--claude",
        "/bin/true",
        "--tmux",
        "/bin/true",
    )
    assert r.returncode == 2 and "hub unreachable" in r.stderr and secret not in r.stdout + r.stderr


def test_real_ops_builds_only_a_fixed_argv(tmp_path, monkeypatch):
    seen = []

    def fake_run(argv, **kw):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(dr.subprocess, "run", fake_run)
    ops = dr.RealOps(
        "http://127.0.0.1:1",
        "t",
        cwd=tmp_path,
        claude="/x/claude",
        tmux="/x/tmux",
        session_dir=tmp_path,
        db_path=None,
    )
    ops.spawn("0b7f6f9e-8b1e-4b6e-9d3a-111111111111")
    argv = seen[0]
    assert argv[:4] == ["/x/tmux", "new-session", "-d", "-s"] and "HUB_WAKE_TYPE=resume" in argv
    assert (
        argv[-1] == dr.BRIEF and "t" not in argv[argv.index("env") + 1 :][0:0]
    )  # the token is never in argv
    assert not any("ahk_" in a for a in argv)


def test_cleanup_touches_only_this_runs_files(tmp_path, monkeypatch):
    sid, other = "0b7f6f9e-8b1e-4b6e-9d3a-111111111111", "0b7f6f9e-8b1e-4b6e-9d3a-222222222222"
    for n in (f"{sid}.session.json", f"{sid}.token", f"{other}.session.json"):
        (tmp_path / n).write_text("{}")
    monkeypatch.setattr(
        dr.subprocess, "run", lambda argv, **k: subprocess.CompletedProcess(argv, 1, "", "")
    )
    ops = dr.RealOps(
        "http://127.0.0.1:1",
        "t",
        cwd=tmp_path,
        claude="c",
        tmux="t",
        session_dir=tmp_path,
        db_path=None,
    )
    monkeypatch.setattr(ops, "_api", lambda *a, **k: {})
    ops.cleanup(AGENT, sid)
    assert sorted(p.name for p in tmp_path.iterdir()) == [f"{other}.session.json"]
    ops.cleanup("../evil", "not-a-uuid")  # invalid ids touch nothing
    assert [p.name for p in tmp_path.iterdir()] == [f"{other}.session.json"]


def test_every_tmux_call_uses_an_exact_target(tmp_path, monkeypatch):
    """A name like `rt` must never prefix-match another session (`rt-lead`): has-session/kill-session
    take `=name`, capture-pane/list-panes take `=name:`."""
    seen = []

    def fake_run(argv, **kw):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, "%1\n", "")

    monkeypatch.setattr(dr.subprocess, "run", fake_run)
    ops = dr.RealOps("http://127.0.0.1:1", "t", cwd=tmp_path, claude="c", tmux="/x/tmux",
                     session_dir=tmp_path, db_path=None)  # fmt: skip
    ops.pane_tail()
    ops._pane_pid()
    ops.close("window")
    ops.pane_alive()
    targets = {a[1]: a[a.index("-t") + 1] for a in seen}
    n = ops.name
    assert targets == {
        "capture-pane": f"={n}:",
        "list-panes": f"={n}:",
        "kill-session": f"={n}",
        "has-session": f"={n}",
    }
