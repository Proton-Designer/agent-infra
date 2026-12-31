"""TYPE-ONCE: hub lines typed into a pane never merge with a person's typing. Real tmux on its own server, a real attached
client standing for the person, and a small program that draws Claude Code's input box and records what gets submitted."""

from __future__ import annotations

import itertools
import os
import pty
import random
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from hub_teams import supervisor, typeonce

pytestmark = pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not installed")

RING = "Check your hub inbox: read_inbox with mentions_only=true first"
BOX = r"""
import os, select, sys, tty
log, busy = sys.argv[1], sys.argv[2]
tty.setraw(0)
buf, was = "", None
def draw():
    top = "\u273b Working\u2026 (3s \u00b7 esc to interrupt)" if os.path.exists(busy) else ""
    bar = "\u2500" * 40
    rows = [top, bar, "\u276f " + buf, bar, "  \u23f5\u23f5 bypass permissions on"]
    sys.stdout.write("\x1b[H" + "\r\n".join(r + "\x1b[K" for r in rows))  # in place: nothing goes to scrollback
    sys.stdout.flush()
sys.stdout.write("\x1b[?2004h")
draw()
while True:
    if select.select([0], [], [], 0.1)[0]:
        for ch in os.read(0, 4096).decode().replace("\x1b[200~", "").replace("\x1b[201~", ""):
            if ch == "\r":
                with open(log, "a") as f:
                    f.write(buf + "\n")
                buf = ""
            elif ch.isprintable():
                buf += ch
        draw()
    elif os.path.exists(busy) != was:
        was = os.path.exists(busy)
        draw()
"""


class Pane:
    def __init__(self, tmp: Path):
        sock = f"typeonce-{uuid.uuid4().hex[:8]}"
        self.tmux = tmp / "tmux"
        self.tmux.write_text(
            f'#!/bin/sh\nexec {shutil.which("tmux")} -L {sock} -f /dev/null "$@"\n'
        )
        self.tmux.chmod(0o755)
        self.log, self.busy = tmp / "submitted", tmp / "busy"
        self.log.touch()
        box = tmp / "box.py"
        box.write_text(BOX)
        cmd = f"{sys.executable} {box} {self.log} {self.busy}"
        self.run("new-session", "-d", "-s", "t", "-n", "w", "-x", "100", "-y", "20", cmd)
        self.master, slave = pty.openpty()
        self.client = subprocess.Popen(
            [str(self.tmux), "attach", "-t", "t"],
            stdin=slave, stdout=slave, stderr=slave, env={**os.environ, "TERM": "xterm"},
        )  # fmt: skip
        os.close(slave)
        threading.Thread(target=self._drain, daemon=True).start()
        self.until(lambda: "bypass permissions on" in self.screen())
        self.until(lambda: self.run("list-clients").stdout.strip())
        time.sleep(3.2)  # attaching counts as activity

    def _drain(self) -> None:
        try:
            while os.read(self.master, 65536):
                pass
        except OSError:
            pass

    def run(self, *a: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([str(self.tmux), *a], capture_output=True, text=True, timeout=10)

    def screen(self) -> str:
        return self.run("capture-pane", "-p", "-t", "=t:=w").stdout

    def until(self, cond, seconds: float = 10) -> None:
        end = time.time() + seconds
        while not cond():
            assert time.time() < end, "timed out: " + self.screen()
            time.sleep(0.05)

    def keys(self, text: str) -> None:
        """The person: bytes from the attached client."""
        os.write(self.master, text.encode())

    def submitted(self) -> list[str]:
        return self.log.read_text().splitlines()

    def ring(self, **kw) -> str:
        return typeonce.type_once("=t:=w", RING, tmux=str(self.tmux), **kw)

    def close(self) -> None:
        self.run("kill-server")
        self.client.kill()
        self.client.wait()
        os.close(self.master)


@pytest.fixture
def pane(tmp_path):
    p = Pane(tmp_path)
    yield p
    p.close()


def test_an_idle_empty_box_gets_the_line_once(pane):
    assert pane.ring() == ""
    pane.until(lambda: pane.submitted() == [RING])


def test_half_typed_text_is_never_submitted(pane):
    pane.keys("half a li")
    pane.until(lambda: "half a li" in pane.screen())
    time.sleep(3.2)  # long idle: only the box says he is mid-sentence
    assert pane.ring() == "input_not_empty"
    assert pane.submitted() == [] and "❯ half a li" in pane.screen()
    pane.keys("ne\r")
    pane.until(lambda: pane.submitted() == ["half a line"])


def test_a_key_after_the_look_refuses_the_send_and_leaves_nothing_behind(pane):
    def run(argv):
        out = typeonce._run(argv)
        if "capture-pane" in argv:  # he starts typing between the look and the paste
            pane.keys("n")
            pane.until(lambda: "❯ n" in pane.screen())
        return out

    assert pane.ring(run=run) == "person_typing"
    assert pane.submitted() == [] and RING not in pane.screen()
    assert pane.run("list-buffers").stdout == ""


def test_random_typing_against_constant_rings_merges_nothing(pane):
    rng, his, stop = random.Random(13), [], threading.Event()
    # every kind of pause comes round: picked at random, 25 s now and then held no pause long enough for a ring, and nothing was tested
    pauses = itertools.cycle((0.0, 3.5, 0.2, 4.0, 1.0))

    def person() -> None:
        while not stop.is_set():
            line = (
                f"line {len(his)} "
                + "".join(rng.choice("abcdef ") for _ in range(rng.randint(1, 12))).strip()
            )
            for ch in line:
                pane.keys(ch)
                time.sleep(rng.choice((0.0, 0.01, 0.05, 0.3)))
            pane.keys("\r")
            his.append(line.rstrip())
            stop.wait(next(pauses))

    typing = threading.Thread(target=person)
    typing.start()
    rings, end = 0, time.time() + 25
    try:
        while time.time() < end:
            rings += pane.ring() == ""
            time.sleep(rng.random() * 0.1)
    finally:
        stop.set()
        typing.join()
    pane.until(lambda: len(pane.submitted()) == len(his) + rings)
    got = [x.rstrip() for x in pane.submitted()]
    assert rings >= 1 and [x for x in got if x != RING] == his and got.count(RING) == rings


def test_a_busy_pane_is_retried_later_not_dropped(pane, monkeypatch, capsys):
    monkeypatch.setattr(typeonce, "RETRY_S", 0.3)
    args = ["--target", "=t:=w", "--tmux", str(pane.tmux)]
    pane.busy.touch()
    pane.until(lambda: "esc to interrupt" in pane.screen())
    assert typeonce.main([*args, "--", "do the thing"]) == 3
    assert "NOT SENT (busy)" in capsys.readouterr().err and pane.submitted() == []
    threading.Timer(2.0, pane.busy.unlink).start()
    assert typeonce.main([*args, "--wait", "20", "--", "do the thing"]) == 0
    pane.until(lambda: pane.submitted() == ["do the thing"])


def test_a_busy_pane_takes_a_pause_request_only_into_an_empty_box(pane):
    pane.busy.touch()
    pane.until(lambda: "esc to interrupt" in pane.screen())
    pane.keys("mine")
    pane.until(lambda: "mine" in pane.screen())
    time.sleep(3.2)
    assert pane.ring(allow_busy=True) == "input_not_empty"
    pane.keys("\r")
    pane.until(lambda: pane.submitted() == ["mine"])
    time.sleep(3.2)
    assert pane.ring() == "busy" and pane.ring(allow_busy=True) == ""
    pane.until(lambda: pane.submitted() == ["mine", RING])


def test_text_is_typed_literally_from_the_script_entry_point(pane):
    text = "keep: 'a' \"b\" #{pane_id} $HOME ; x;"
    script = Path(typeonce.__file__)
    python = (
        shutil.which("python3", path="/usr/bin") or sys.executable
    )  # what the scripts run it with
    done = subprocess.run(
        [python, str(script), "--target", "=t:=w", "--tmux", str(pane.tmux), "--", text],
        capture_output=True, text=True, timeout=30,
    )  # fmt: skip
    assert done.returncode == 0, done.stderr
    pane.until(lambda: pane.submitted() == [text])


def test_a_line_the_supervisor_could_not_type_is_owed_and_typed_later(tmp_path):
    answers, typed = ["input_not_empty", "person_typing", ""], []

    def fake_type(session, window, text, **_):
        typed.append(text)
        return answers.pop(0)

    me = SimpleNamespace(t=SimpleNamespace(type=fake_type), log=lambda *a, **k: None)
    me._owed = supervisor.TeamSupervisor._owed
    me._try = lambda *a, **k: supervisor.TeamSupervisor._try(me, *a, **k)  # type: ignore[arg-type]
    member = SimpleNamespace(agent_id="m1", window="w")
    spec = SimpleNamespace(team_dir=tmp_path, tmux_session="t", slug="s", members=[member])
    supervisor.TeamSupervisor._tell(me, spec, member, "Resume, {agent}")  # type: ignore[arg-type]
    supervisor.TeamSupervisor._retry_owed(me, spec)  # type: ignore[arg-type]
    assert (tmp_path / "OWED-m1.txt").exists()
    supervisor.TeamSupervisor._retry_owed(me, spec)  # type: ignore[arg-type]
    assert typed == ["Resume, m1"] * 3 and not (tmp_path / "OWED-m1.txt").exists()


@pytest.mark.guard
def test_nothing_else_types_into_a_pane():
    """A new caller of send-keys -l or a typed Enter goes through hub_teams/typeonce.py instead."""
    root = Path(__file__).resolve().parents[2]
    typing = re.compile(r"send-keys|paste-buffer")
    allowed = {
        "hub_teams/typeonce.py": None,
        "hub_teams/tmuxio.py": 1,  # key(): one named key at a launch dialog of a session nobody has seen yet
        "scripts/redteam-spectre.py": 1,  # Escape in its own scratch session
        "hub_teams/assets/hub_card.py": 0,
    }
    found = {}
    for folder in ("hub_teams", "hub_node", "scripts", "workers", "ops", "foundry"):
        for p in (root / folder).rglob("*"):
            if p.suffix not in (".py", ".sh", "") or not p.is_file():
                continue
            lines = p.read_text(errors="ignore").splitlines()
            n = sum(1 for ln in lines if typing.search(ln) and not ln.lstrip().startswith("#"))
            if n:
                found[str(p.relative_to(root))] = n
    assert {k: v for k, v in found.items() if allowed.get(k, -1) not in (None, v)} == {}


def test_the_install_step_replaces_every_installed_copy_that_types(tmp_path):
    """eng1's review: agents run the skill folder's copies, so shipping includes installing these."""
    overnight = Path(__file__).resolve().parents[2] / "scripts" / "overnight"
    once = tmp_path / "typeonce.py"
    once.write_text("")
    names = [
        "send-to-agent.sh",
        "self-slash.sh",
        "compact-agent.sh",
        "start-team.sh",
        "watchdog.sh",
    ]
    for name in names:
        (tmp_path / name).write_text('tmux send-keys -t x -l "$msg"\n')
    run = ["bash", str(overnight / "install-skill-scripts.sh"), str(tmp_path)]
    env = {**os.environ, "TYPEONCE": str(tmp_path / "missing")}
    assert subprocess.run(run, env=env, capture_output=True).returncode == 3
    assert "send-keys" in (tmp_path / names[0]).read_text()  # nothing replaced before the deploy
    env["TYPEONCE"] = str(once)
    subprocess.run(run, env=env, capture_output=True, check=True)
    for name in names:
        assert (tmp_path / name).read_bytes() == (overnight / name).read_bytes()
        assert "send-keys" in (tmp_path / f"{name}.bak").read_text()
        assert os.access(tmp_path / name, os.X_OK)
    typing = [n for n in names if "typeonce" not in (tmp_path / n).read_text()]
    assert typing == []


def test_a_lower_case_key_hint_is_a_dialog():
    """Claude Code 2.1.358 writes the bypass question's hint in lower case."""
    from hub_teams import dialogs

    pane = "  ❯ No, exit\n    Yes, I accept\n\n  enter to confirm · esc to cancel"
    assert dialogs.showing_dialog(pane)
    assert not dialogs.showing_dialog(pane + "\n─────\n❯ \n─────\n  ⏵⏵ bypass permissions on")


def test_a_busy_line_is_not_a_dialog():
    from hub_teams import dialogs

    assert not dialogs.showing_dialog("✻ Working…\n─────\n❯ \n─────\n  esc to interrupt")


def test_the_development_question_is_answered_in_either_case():
    from hub_teams import dialogs

    pane = "  WARNING: Loading development channels\n  Channels: server:hub\n\n  ❯ 1. I am using this for local development\n    2. Exit\n\n  Enter to confirm · Esc to cancel"
    for p in (pane, pane.replace("Enter to", "enter to").replace("Esc to", "esc to")):
        pressed: list[str] = []
        assert dialogs.answer_once(p, pressed.append, lambda _s: None) and pressed == ["Enter"]


def test_a_lower_case_question_keeps_its_kind():
    from hub_teams import dialogs

    pane = f"  Which one?\n  ❯ 1. Staging\n    2. {dialogs.QUESTION_ROWS[0]}\n\n  enter to select · esc to cancel"
    assert dialogs.dialog_kind(pane) == ("question", "")
