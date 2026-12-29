"""Sage's reviewer-3 cases for item 13 (sage/issue-findings @e73afcd6), run against hub_teams.typeonce itself (the original
carried its own copy of the design). The two cases showing that "type, look again, Enter" still merges are not here: that
design was rejected and nothing implements it. A real attached client types; the tmux server is private."""

import os
import pty
import select
import sys
import threading
import time

import pytest

from hub_teams import identity, screen, typeonce
from hub_teams.tmuxio import Tmux
from tests.hub_teams.test_engine import wait_for
from tests.hub_teams.test_typing_repro import TUI, own_tmux_server  # noqa: F401

S, W = f"rev3-{os.getpid()}", "lead"
TEXT = "Check your hub inbox: read_inbox with mentions_only=true first"
T = f"={S}:={W}"


@pytest.fixture
def box(tmp_path):
    tui = TUI.replace('"\\x1b[2J', '"\\x1b[?2004h\\x1b[2J', 1).replace(
        'for ch in os.read(0, 4096).decode(errors="ignore"):',
        "for ch in os.read(0, 4096).decode(errors=\"ignore\").replace(chr(27)+'[200~','').replace(chr(27)+'[201~',''):",
    )
    (tmp_path / "tui.py").write_text(tui)
    log = tmp_path / "s.log"
    log.touch()
    t = Tmux()
    assert t.new_session(S, W, str(tmp_path), f"{sys.executable} {tmp_path / 'tui.py'} {log}")

    def look():
        return identity.without_dim(t.pane_styled(S, W))

    assert wait_for(lambda: screen.blocker(look()) == "", 10, 0.1), look()
    # a REAL attached client: he types through tmux, not with send-keys
    pid, fd = pty.fork()
    if pid == 0:
        os.environ["TERM"] = "xterm-256color"
        os.execvp("tmux", ["tmux", "attach", "-t", f"={S}"])
    stop = threading.Event()

    def drain():
        while not stop.is_set():
            if select.select([fd], [], [], 0.1)[0]:
                try:
                    os.read(fd, 65536)
                except OSError:
                    return

    threading.Thread(target=drain, daemon=True).start()
    time.sleep(3.2)  # attaching counts as activity
    yield t, look, lambda: log.read_text().splitlines(), lambda s: os.write(fd, s.encode())
    stop.set()
    t.kill_session(S)


def atomic_ring(look, before=lambda: None):
    def run(argv):
        out = typeonce._run(argv)
        if "capture-pane" in argv:
            before()
        return out

    return typeonce.type_once(T, TEXT, run=run) or "rung"


def test_atomic_rings_when_quiet(box):
    t, look, sub, he = box
    assert atomic_ring(look) == "rung"
    assert wait_for(lambda: sub() == [TEXT], 3, 0.1), sub()


def test_atomic_refuses_a_key_after_the_look(box):
    t, look, sub, he = box
    assert atomic_ring(look, lambda: (he("n"), time.sleep(0.05))) == "person_typing"
    time.sleep(0.5)
    assert sub() == [] and "❯ n" in look()


def test_atomic_under_a_storm_of_keys_never_merges(box):
    """He types one letter then a pause, over and over, while rings are tried all the time."""
    t, look, sub, he = box
    stop = threading.Event()
    typed = []

    def human():
        import random

        while not stop.is_set():
            time.sleep(random.uniform(0.0, 4.5))
            he("xy")
            typed.append(1)
            time.sleep(random.uniform(0, 0.3))
            he("\r")

    th = threading.Thread(target=human)
    th.start()
    end, res = time.time() + 40, []
    while time.time() < end:
        res.append(atomic_ring(look))
        time.sleep(0.02)
    stop.set()
    th.join()
    time.sleep(0.5)
    got = sub()
    print(len(typed), {r: res.count(r) for r in set(res)}, {g: got.count(g) for g in set(got)})
    assert res.count("rung") > 3 and set(got) <= {TEXT, "xy", ""}
    assert got.count(TEXT) == res.count("rung")
