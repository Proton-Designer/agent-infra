# ruff: noqa: F811
"""Investigator D, item 13. Real tmux throughout. Each test states what SHOULD hold; FAILED = main does not hold it."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from hub_node import actions
from hub_teams import identity, launcher, screen, supervisor
from hub_teams import librarian_compact as lc
from hub_teams.spec import parse_spec, spec_dict_from_hub
from hub_teams.tmuxio import Tmux
from tests.hub_teams.test_adopted import payload
from tests.hub_teams.test_engine import Rig, rig, wait_for  # noqa: F401

# a claude-like box: raw mode, redrawn at every key, Enter submits the whole line
TUI = r'''
import os, sys, termios, tty
tty.setraw(0); log = open(sys.argv[1], "a", buffering=1); buf = ""
while True:
    sys.stdout.write("\x1b[2J\x1b[H" + "─" * 40 + "\r\n❯ " + buf + "\r\n" + "─" * 40 + "\r\n  ⏵⏵ bypass permissions on\r\n"); sys.stdout.flush()
    for ch in os.read(0, 4096).decode(errors="ignore"):
        if ch in "\r\n":
            log.write(buf + "\n"); buf = ""
        else:
            buf += ch
'''
S, W = f"reproD-{os.getpid()}", "lead"


@pytest.fixture
def box(tmp_path):
    (tmp_path / "tui.py").write_text(TUI)
    log = tmp_path / "submitted.log"
    log.touch()
    t = Tmux()
    assert t.new_session(S, W, str(tmp_path), f"{sys.executable} {tmp_path / 'tui.py'} {log}")
    look = lambda: identity.without_dim(t.pane_styled(S, W))  # noqa: E731
    assert wait_for(lambda: screen.blocker(look()) == "", 10, 0.1), look()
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
    """hub-node looks once, then two processes: the text, Enter. He types in between (forced here to be repeatable)."""
    t, look, submitted = box
    assert screen.blocker(look()) == ""
    first = ["tmux", "send-keys", "-t", f"={S}:={W}", "-l", actions.TMUX_TEXT]
    start = time.monotonic()
    subprocess.run(first, check=True)
    gap = time.monotonic() - start
    owner_types("no wait", 0).join()
    subprocess.run(["tmux", "send-keys", "-t", f"={S}:={W}", "Enter"], check=True)
    assert wait_for(lambda: submitted() != [], 5, 0.1)
    assert submitted()[0] == actions.TMUX_TEXT, (submitted(), f"one send-keys took {gap * 1000:.0f} ms")


# ---- typing with no look at the box at all ------------------------------------------------------------------------------------
def half(rig: Rig, agent_window: str) -> None:
    rig.tmux._run("send-keys", "-t", f"=team-{rig.slug}:={agent_window}", "-l", "half a line from Ayman ")  # noqa: SLF001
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
    op = {"phase": "checkpoint", "mode": "rotate", "since": time.time() - 60, "pct": 80, "reason": "t"}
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


# ---- which launches take the in-chat channel ------------------------------------------------------------------------------------
ALLOWED = {"channelsEnabled": True, "allowedChannelPlugins": [{"marketplace": "agent-infra", "plugin": "agent-hub"}]}


def launched(tmp_path: Path, sh: str) -> str:
    managed = tmp_path / "managed.json"
    managed.write_text(json.dumps(ALLOWED))
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "MANAGED_SETTINGS": str(managed)}
    got = subprocess.run(["bash", "-c", sh], env=env, capture_output=True, text=True, timeout=30)
    assert got.returncode == 0, got.stderr
    return got.stdout


def test_a_new_teams_member_is_launched_with_the_channel(rig, tmp_path):
    """The log: "then makes it default for new teams". A team made from the console, on a machine whose managed file allows it."""
    assert rig.provision().ok
    s = rig.spec()
    fake = tmp_path / "claude-says"
    fake.write_text('#!/bin/sh\necho "push=${HUB_CHANNEL_PUSH:-} args=$*"\n')
    fake.chmod(0o755)
    for m in s.members:
        out = launched(tmp_path, launcher.render_launch_sh(s, m, "http://127.0.0.1:8700", claude=str(fake), token_cmd="echo tok"))
        assert "--channels" in out, f"{m.agent_id}: {out.strip()[:400]}"


def test_control_an_adopted_member_is(tmp_path):
    """CONTROL (passes): 04f589cd."""
    d = spec_dict_from_hub(payload(tmp_path))
    d["run_id"] = "R"
    s = parse_spec(d, (tmp_path.parent,))
    fake = tmp_path / "claude-says"
    fake.write_text('#!/bin/sh\necho "push=${HUB_CHANNEL_PUSH:-} args=$*"\n')
    fake.chmod(0o755)
    Path(s.home_dir).mkdir(parents=True, exist_ok=True)
    out = launched(tmp_path, launcher.render_launch_sh(s, s.members[0], "http://127.0.0.1:8700", claude=str(fake), token_cmd="echo tok"))
    assert "--channels" in out


_ = asyncio


DIALOG = "⏺ Which one should I delete?\n❯ 1. The production copy\n  2. Neither\n  Type something\nEnter to select · Esc to cancel\n"


def test_lifting_a_pause_presses_nothing_on_an_open_question(rig, monkeypatch):
    """Enter on a dialog takes its highlighted answer: the supervisor would answer in Ayman's place."""
    assert rig.provision().ok
    s = rig.spec()
    assert screen.blocker(DIALOG) == "dialog"  # the one judgement knows; the caller never asks it
    monkeypatch.setattr(rig.tmux, "pane", lambda *_a, **_k: DIALOG)
    monkeypatch.setattr(rig.tmux, "pane_styled", lambda *_a, **_k: DIALOG)
    typed: list[str] = []
    monkeypatch.setattr(rig.tmux, "type", lambda _s, w, text: typed.append(f"{w}: {text[:30]} + Enter"))
    rig.sup.resume_team(s)
    assert typed == []
