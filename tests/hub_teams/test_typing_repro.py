# ruff: noqa: F811
"""Sage's item 13 reproductions (investigator D, sage/issue-findings @e73afcd6), now guarding the fix. Changed from the
original only where it could not reach the product: a private tmux server; the hub-node case drives hub-node's own command
(it used to type with two send-keys written in the test); the open-question case watches tmux itself (the look moved inside
Tmux.type). The two console-team channel cases are not here: that fix is not part of TYPE-ONCE."""

from __future__ import annotations

import json
import os
import pty
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from hub_node import actions
from hub_teams import identity, screen, supervisor, typeonce
from hub_teams import librarian_compact as lc
from hub_teams.tmuxio import Tmux
from tests.hub_teams.conftest import on_server
from tests.hub_teams.test_engine import Rig, rig, wait_for  # noqa: F401

# a claude-like box: raw mode, redrawn at every key, Enter submits the whole line
TUI = r"""
import os, sys, termios, tty
tty.setraw(0); log = open(sys.argv[1], "a", buffering=1); buf = ""
while True:
    sys.stdout.write("\x1b[2J\x1b[H" + "─" * 40 + "\r\n❯ " + buf + "\r\n" + "─" * 40 + "\r\n  ⏵⏵ bypass permissions on\r\n"); sys.stdout.flush()
    for ch in os.read(0, 4096).decode(errors="ignore"):
        if ch in "\r\n":
            log.write(buf + "\n"); buf = ""
        else:
            buf += ch
"""
S, W = f"reproD-{os.getpid()}", "lead"


@pytest.fixture(autouse=True)
def own_tmux_server(monkeypatch):
    """Every `tmux` here goes to a server of its own, never the one people are working in."""
    folder = tempfile.mkdtemp(prefix="tx")
    monkeypatch.setenv("TMUX_TMPDIR", folder)
    monkeypatch.delenv("TMUX", raising=False)
    yield
    subprocess.run(on_server(folder, "kill-server"), capture_output=True)
    shutil.rmtree(folder, ignore_errors=True)


@pytest.fixture
def box(tmp_path):
    (tmp_path / "tui.py").write_text(TUI)
    log = tmp_path / "submitted.log"
    log.touch()
    t = Tmux()
    assert t.new_session(S, W, str(tmp_path), f"{sys.executable} {tmp_path / 'tui.py'} {log}")
    look = lambda: identity.without_dim(t.pane_styled(S, W))  # noqa: E731
    assert wait_for(lambda: screen.blocker(look()) == "", 10, 0.1), look()
    time.sleep(3.2)  # a session just made counts as someone active
    yield t, look, lambda: log.read_text().splitlines()
    t.kill_session(S)


class Spec:
    tmux_session = S


class M:
    window = W


def owner_types(text: str, after: float) -> threading.Thread:
    def go():
        time.sleep(after)
        subprocess.run(["tmux", "send-keys", "-t", f"={S}:={W}", "-l", text], check=True)

    th = threading.Thread(target=go)
    th.start()
    return th


def test_control_a_half_typed_line_is_never_rung(box):
    """CONTROL (passes): what he typed before the look holds the ring back."""
    t, look, submitted = box
    owner_types("half a line", 0).join()
    assert supervisor.ring_pane(t, Spec, M, look) == "skipped:input_not_empty"  # type: ignore[arg-type]
    assert submitted() == []


def test_typing_that_starts_while_the_doorbell_is_typed_is_not_sent_with_it(box):
    """The looks are at 0 s and 1 s, the text goes in right after, Enter 0.8 s later (tmuxio.type)."""
    t, look, submitted = box
    th = owner_types("no wait, dont", 1.4)
    assert supervisor.ring_pane(t, Spec, M, look) == "rung"  # type: ignore[arg-type]
    th.join()
    assert wait_for(lambda: submitted() != [], 5, 0.1)
    assert submitted()[0] == supervisor.DOORBELL_TEXT, submitted()


def test_the_same_for_hub_nodes_ring(box):
    """hub-node looks, then sends one guarded command: a key from the attached person in between refuses it."""
    t, look, submitted = box
    subprocess.run(
        ["tmux", "set-option", "-t", S, "window-size", "manual"], check=True
    )  # attaching must not reflow the box
    pid, fd = pty.fork()
    if pid == 0:
        os.environ["TERM"] = "xterm-256color"
        os.execvp("tmux", ["tmux", "attach", "-t", f"={S}"])
    try:
        time.sleep(3.2)  # attaching counts as activity
        looked_at = time.time()
        assert screen.blocker(look()) == ""
        os.write(fd, b"no wait")
        assert wait_for(lambda: "no wait" in look(), 5, 0.1)
        bins = SimpleNamespace(tmux="tmux", path=os.environ["PATH"], home=Path.home(), extra_env={})
        cmd = actions.type_command(f"{S}:0.0", bins, looked_at)  # type: ignore[arg-type]
        got = subprocess.run(cmd.argv, capture_output=True, text=True, check=True)
        assert got.stdout.strip() != typeonce.SENT and submitted() == [], (got.stdout, submitted())
        assert actions.TMUX_TEXT not in look()
    finally:
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)


# ---- typing with no look at the box at all ------------------------------------------------------------------------------------
def half(rig: Rig, agent_window: str) -> None:
    rig.tmux._run(
        "send-keys", "-t", f"=team-{rig.slug}:={agent_window}", "-l", "half a line from Ayman "
    )  # noqa: SLF001
    time.sleep(0.3)


def merged(rig: Rig, agent: str) -> list[str]:
    return [x for x in rig.messages(agent) if "half a line" in x and x != "half a line from Ayman"]


def test_lifting_a_usage_pause_does_not_send_his_half_typed_line(rig):
    assert rig.provision().ok
    s = rig.spec()
    half(rig, s.lead.window)
    rig.sup.resume_team(s)
    wait_for(lambda: rig.messages(rig.lead) != [], 6)
    assert merged(rig, rig.lead) == []


def test_managed_compaction_does_not_send_his_half_typed_line(rig):
    assert rig.provision().ok
    s = rig.spec()
    half(rig, s.lead.window)
    rig.set_ctx(rig.lead, 80)
    rig.sup.tick()
    wait_for(lambda: rig.messages(rig.lead) != [], 6)
    assert merged(rig, rig.lead) == [], rig.events[-4:]


def test_a_clear_is_never_joined_to_his_half_typed_line(rig):
    assert rig.provision().ok
    s = rig.spec()
    half(rig, s.lead.window)
    plan = s.team_dir / f"RESUME_PLAN-{rig.lead}.md"
    plan.write_text("x")
    op = {
        "phase": "checkpoint",
        "mode": "rotate",
        "since": time.time() - 60,
        "pct": 80,
        "reason": "t",
    }
    rig.sup._advance_op(s, s.lead, op, {"ops": {rig.lead: op}}, 80.0, False, time.time())  # noqa: SLF001
    wait_for(lambda: rig.messages(rig.lead) != [], 6)
    assert merged(rig, rig.lead) == []


def test_the_librarians_compaction_does_not_send_a_half_typed_line(box, tmp_path):
    t, look, submitted = box
    owner_types("half a line from Ayman ", 0).join()
    folder, projects = tmp_path / "lib", tmp_path / "projects"
    folder.mkdir()
    d = projects / "".join(c if c.isalnum() else "-" for c in str(folder))
    d.mkdir(parents=True)
    row = {"type": "assistant", "message": {"model": "claude-sonnet-5-5", "usage": {"input_tokens": 1, "cache_read_input_tokens": 700_000}}}  # fmt: skip
    (d / "s.jsonl").write_text(json.dumps(row) + "\n")
    c = lc.Compactor(tmux=t, session=S, folder=folder, projects_dir=projects, threshold=55)
    print(c.step())
    wait_for(lambda: submitted() != [], 5, 0.1)
    assert not [x for x in submitted() if x.startswith("half a line")], submitted()


DIALOG = "⏺ Which one should I delete?\n❯ 1. The production copy\n  2. Neither\n  Type something\nEnter to select · Esc to cancel\n"


def test_lifting_a_pause_presses_nothing_on_an_open_question(rig, monkeypatch):
    """Enter on a dialog takes its highlighted answer: the supervisor would answer in Ayman's place."""
    assert rig.provision().ok
    s = rig.spec()
    assert screen.blocker(DIALOG) == "dialog"  # the one judgement knows; the caller never asks it
    sent: list[list[str]] = []
    real = typeonce.type_once

    def spy(target, text, **kw):
        def run(argv):
            if "capture-pane" in argv:
                return subprocess.CompletedProcess(argv, 0, DIALOG, "")
            sent.append(argv)
            return subprocess.CompletedProcess(argv, 0, typeonce.SENT, "")

        return real(target, text, **{**kw, "run": run})

    monkeypatch.setattr(typeonce, "type_once", spy)
    rig.sup.resume_team(s)
    assert sent == []
