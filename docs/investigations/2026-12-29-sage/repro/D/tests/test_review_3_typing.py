"""Reviewer 3, item 13: does the author's design (type, re-read, Enter only if exactly ours) close the merge, and is there one that does?
Design B: decide and act inside ONE tmux command. tmux stamps #{session_activity} at every key a client sends, before the key
reaches the pane, and runs a command list without serving clients in between."""
import os, pty, select, subprocess, sys, threading, time
import pytest
from hub_teams import identity, screen
from hub_teams.tmuxio import Tmux
from tests.test_repro_D_typing import TUI
from tests.hub_teams.test_engine import wait_for

S, W = f"rev3-{os.getpid()}", "lead"
TEXT = "Check your hub inbox: read_inbox with mentions_only=true first"
T = f"={S}:={W}"


@pytest.fixture
def box(tmp_path):
    tui = TUI.replace('"\\x1b[2J', '"\\x1b[?2004h\\x1b[2J', 1).replace("for ch in os.read(0, 4096).decode(errors=\"ignore\"):", "for ch in os.read(0, 4096).decode(errors=\"ignore\").replace(chr(27)+'[200~','').replace(chr(27)+'[201~',''):")
    (tmp_path / "tui.py").write_text(tui)
    log = tmp_path / "s.log"; log.touch()
    t = Tmux()
    assert t.new_session(S, W, str(tmp_path), f"{sys.executable} {tmp_path/'tui.py'} {log}")
    look = lambda: identity.without_dim(t.pane_styled(S, W))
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
                try: os.read(fd, 65536)
                except OSError: return
    threading.Thread(target=drain, daemon=True).start()
    time.sleep(2.5)
    yield t, look, lambda: log.read_text().splitlines(), lambda s: os.write(fd, s.encode())
    stop.set(); t.kill_session(S)


def tm(*a): return subprocess.run(["tmux", *a], capture_output=True, text=True).stdout.strip()


def author_ring(look, before_enter=lambda: None):
    if screen.blocker(look()): return "skipped"
    tm("send-keys", "-t", T, "-l", TEXT); time.sleep(0.8)
    last = [x for x in look().splitlines() if x.startswith("❯")][-1].rstrip()  # the box, not the redraws above it
    if last != f"❯ {TEXT}": return "skipped:merged"
    before_enter()
    tm("send-keys", "-t", T, "Enter"); return "rung"


def atomic_ring(look, before=lambda: None, quiet=2):
    seen = int(time.time())
    if screen.blocker(look()): return "skipped"
    before()
    tm("set-buffer", "-b", "ring", TEXT)
    out = tm("if-shell", "-F", "-t", T, f"#{{e|<:#{{session_activity}},{seen - quiet + 1}}}",
             f"paste-buffer -p -d -b ring -t '{T}' ; send-keys -t '{T}' Enter ; display-message -p rung", "display-message -p skipped:he_is_typing")
    return out


def test_author_design_he_types_between_reread_and_enter(box):
    t, look, sub, he = box
    r = author_ring(look, lambda: (he("no wait"), time.sleep(0.05)))
    time.sleep(0.5)
    assert sub() in ([], [TEXT]), (r, sub())


def test_author_design_a_merge_leaves_the_pane_unringable(box):
    t, look, sub, he = box
    threading.Timer(0.3, he, ("no wait",)).start()
    r = author_ring(look)
    assert r == "skipped:merged"
    assert sub() == []
    time.sleep(3)
    assert screen.blocker(look()) == "", "our own text is still in his box: every later ring is refused, and his Enter sends both"


def test_atomic_rings_when_quiet(box):
    t, look, sub, he = box
    assert atomic_ring(look) == "rung"
    assert wait_for(lambda: sub() == [TEXT], 3, 0.1), sub()


def test_atomic_refuses_a_key_after_the_look(box):
    t, look, sub, he = box
    assert atomic_ring(look, lambda: (he("n"), time.sleep(0.05))) == "skipped:he_is_typing"
    time.sleep(0.5); assert sub() == [] and "❯ n" in look()


def test_atomic_under_a_storm_of_keys_never_merges(box):
    """He types one letter then a pause, over and over, while rings are tried all the time."""
    t, look, sub, he = box
    stop = threading.Event(); typed = []
    def human():
        import random
        while not stop.is_set():
            time.sleep(random.uniform(0.0, 4.5)); he("xy"); typed.append(1); time.sleep(random.uniform(0, .3)); he("\r")
    th = threading.Thread(target=human); th.start()
    end, res = time.time() + 40, []
    while time.time() < end: res.append(atomic_ring(look)); time.sleep(0.02)
    stop.set(); th.join(); time.sleep(0.5)
    got = sub(); print(len(typed), {r: res.count(r) for r in set(res)}, {g: got.count(g) for g in set(got)})
    assert res.count("rung") > 3 and set(got) <= {TEXT, "xy", ""}
    assert got.count(TEXT) == res.count("rung")
