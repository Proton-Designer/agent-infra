# ruff: noqa: F811
"""SIGNIN-FROM-HUB, the host's half: a sign-in started from the hub runs in a hidden terminal, and the agents that stopped on
the old login come back. The real flow and supervisor code with a stand-in `claude`; nothing here signs in anywhere."""

import json
import os
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hub_teams import (
    identity,
    launcher,
    signin_flow,
    signin_restart,
    signin_term,
    signin_watch,
    signins,
)
from hub_teams.api import ApiError
from hub_teams.supervisor import TeamSupervisor
from tests.hub_teams import test_adopted as adopted
from tests.hub_teams.test_engine import needs_tmux, rig, wait_for  # noqa: F401

FAKE = Path(__file__).parent / "fake_claude_login.py"
CODE = "right#c0dec0de"


class Hub:
    """The hub's half as the contract has it: lists what is open, hands a code out once, closes on done or failed."""

    def __init__(self) -> None:
        self.attempts: dict[str, dict[str, Any]] = {}
        self.posts: list[tuple[str, dict[str, Any]]] = []
        self.down = False
        self.down_after = ""  # goes away the moment it has heard this state

    def tap(self, aid: str = "A1", account: str = "main") -> None:
        self.attempts[aid] = {"id": aid, "account": account, "want": "start"}

    def paste(self, code: str, aid: str = "A1") -> None:
        self.attempts[aid].update(want="code", code=code)

    def signins(self, host: str) -> list[dict[str, Any]]:
        if self.down:
            raise ApiError(503, "down")
        out = [dict(a) for a in self.attempts.values()]
        for a in self.attempts.values():
            if a.pop("code", None):
                a["want"] = "wait"
        return out

    def signin_state(self, host: str, aid: str, body: dict[str, Any]) -> None:
        if self.down:
            raise ApiError(503, "down")
        if aid not in self.attempts:
            raise ApiError(404, "not_found")
        self.posts.append((aid, body))
        if self.attempts[aid]["want"] == "start":
            self.attempts[aid]["want"] = "wait"
        if body["state"] in ("done", "failed"):
            del self.attempts[aid]
        if body["state"] == self.down_after:
            self.down = True

    def states(self, aid: str = "A1") -> list[str]:
        return [b["state"] for i, b in self.posts if i == aid]

    def last(self) -> dict[str, Any]:
        return self.posts[-1][1]


def store(home: Path, email: str = "owner@example.com", days: float = 2) -> Path:
    folder = home / ".claude"
    folder.mkdir(parents=True, exist_ok=True)
    ends = (datetime.now(UTC) + timedelta(days=days)).isoformat()
    row = {"loggedIn": True, "authMethod": "claude.ai", "email": email, "orgId": "org-1", "loginExpiresAt": ends}  # fmt: skip
    (folder / "fake-login.json").write_text(json.dumps(row))
    return folder / "fake-login.json"


@pytest.fixture
def box(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    login = store(tmp_path)
    hub, logged = Hub(), []
    now = [1000.0]
    flow = signin_flow.Flow(
        "mini",
        hub,
        tmp_path,
        claude=lambda: str(FAKE),
        log=lambda e, **kw: logged.append((e, kw)),
        clock=lambda: now[0],
    )
    box = SimpleNamespace(home=tmp_path, hub=hub, flow=flow, logged=logged, now=now, login=login)
    yield box
    flow.close()


def step_until(box, cond, seconds: float = 15) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        box.flow.step()
        if cond():
            return
        time.sleep(0.05)
    raise AssertionError(f"not reached; posted {box.hub.posts}, logged {box.logged}")


def to_link(box, account: str = "main") -> None:
    box.hub.tap(account=account)
    step_until(box, lambda: box.hub.states() == ["link"])


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # Z: it ended, and the machine's first process has not collected it yet (seconds on a busy Linux machine)
    return subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()[:1] != "Z"  # fmt: skip


def test_start_link_code_and_the_agents_are_looked_after(box):
    to_link(box)
    assert box.hub.last()["link"] == "https://claude.ai/oauth/authorize?state=s3cretstate"
    box.hub.paste(CODE)
    step_until(box, lambda: "restarting" in box.hub.states())
    asked = []
    box.flow.run_restarts(lambda label: asked.append(label) or (["a"], ["b"], None))
    step_until(box, lambda: not box.flow.open)
    assert asked == ["main"]
    assert box.hub.states() == ["link", "checking", "restarting", "done"]
    done = box.hub.last()
    assert (done["back"], done["not_back"]) == (["a"], ["b"])
    assert datetime.fromisoformat(done["until"]) > datetime.now(UTC) + timedelta(days=29)


def test_a_restart_that_breaks_is_still_done_and_says_so(box):
    to_link(box)
    box.hub.paste(CODE)
    step_until(box, lambda: "restarting" in box.hub.states())
    box.flow.run_restarts(lambda label: 1 / 0)
    step_until(box, lambda: not box.flow.open)
    assert box.hub.states()[-2:] == ["restarting", "done"]
    assert box.hub.last()["error"] == signin_flow.SAY_NO_RESTART


def test_neither_the_code_nor_the_link_nor_who_it_is_is_logged_or_written(box):
    to_link(box)
    box.hub.paste(CODE)
    step_until(box, lambda: "restarting" in box.hub.states())
    said = repr(box.logged)
    written = "".join(
        p.read_text(errors="replace") for p in box.home.rglob("*") if p.is_file() and p != box.login
    )
    for secret in ("c0dec0de", "s3cretstate", "owner@example.com", "org-1"):
        assert secret not in said and secret not in written
    assert "owner@example.com" not in repr(box.hub.posts)


def test_a_code_that_is_not_whole_is_asked_for_again_on_the_same_link(box):
    to_link(box)
    box.hub.paste("right-without-the-rest")
    step_until(box, lambda: box.hub.states() == ["link", "checking", "link"])
    said = box.hub.posts[0][1]["link"]
    assert box.hub.last() == {"state": "link", "link": said, "error": signin_flow.SAY_NOT_WHOLE}
    box.hub.paste(CODE)
    step_until(box, lambda: "restarting" in box.hub.states())


def test_a_control_character_is_never_typed(box):
    to_link(box)
    box.hub.paste("right#\x03")
    step_until(box, lambda: box.hub.states() == ["link", "link"])
    assert box.flow.open["A1"].term.code() is None  # still waiting: nothing reached it


@pytest.mark.parametrize(
    ("code", "why"),
    [
        ("wrong#1", signin_flow.SAY_REFUSED),
        ("same#1", signin_flow.SAY_UNCHANGED),
        ("other#1", signin_flow.SAY_OTHER),
    ],
)
def test_what_went_wrong_is_said(box, code, why):
    before = box.login.read_text()
    to_link(box)
    box.hub.paste(code)
    step_until(box, lambda: not box.flow.open)
    assert box.hub.last() == {"state": "failed", "error": why}
    if not code.startswith("other"):  # that one the command itself has already stored
        assert box.login.read_text() == before


def test_signing_in_again_when_signed_out_still_knows_whose_folder_it_is(box):
    box.login.write_text('{"loggedIn": false}')
    (box.home / ".claude.json").write_text(
        json.dumps(
            {"oauthAccount": {"emailAddress": "owner@example.com", "organizationUuid": "org-1"}}
        )  # fmt: skip
    )
    to_link(box)
    box.hub.paste("other#1")
    step_until(box, lambda: not box.flow.open)
    assert box.hub.last()["error"] == signin_flow.SAY_OTHER


@pytest.mark.parametrize(
    ("mode", "why"),
    [("ends", signin_flow.SAY_ENDED), ("badlink", signin_flow.SAY_BAD_LINK)],
)
def test_a_command_that_misbehaves(box, mode, why):
    (box.home / ".claude" / "fake-mode").write_text(mode)
    box.hub.tap()
    step_until(box, lambda: not box.flow.open)
    assert box.hub.last() == {"state": "failed", "error": why}
    assert "evil.example" not in repr(box.hub.posts)


def pid_of_fake(box) -> int:
    file = box.home / ".claude" / "fake-pid"
    step_until(box, lambda: file.exists() and file.read_text() != "")
    return int(file.read_text())


@pytest.mark.parametrize(
    ("after", "why"),
    [
        (signin_flow.NO_LINK_S + 1, signin_flow.SAY_NO_LINK),
        (signin_flow.LIMIT_S + 1, signin_flow.SAY_LATE),
    ],
)
def test_one_that_hangs_is_ended(box, after, why):
    (box.home / ".claude" / "fake-mode").write_text("hang")
    box.hub.tap()
    pid = pid_of_fake(box)
    box.now[0] += after
    step_until(box, lambda: not box.flow.open)
    assert box.hub.last() == {"state": "failed", "error": why}
    assert wait_for(lambda: not alive(pid))


@pytest.mark.parametrize("how", ["cancel", "the hub forgot it"])
def test_cancel_ends_the_process_and_leaves_the_login(box, how):
    before = box.login.read_text()
    to_link(box)
    pid = pid_of_fake(box)
    if how == "cancel":
        box.hub.attempts["A1"]["want"] = "cancel"
    else:
        box.hub.attempts.clear()
    step_until(box, lambda: not box.flow.open)
    assert box.hub.states() == ["link"]
    assert wait_for(lambda: not alive(pid))
    assert box.login.read_text() == before


def test_the_process_dies_with_the_program_that_started_it(tmp_path):
    """The supervisor killed outright: its end of the terminal closes, and that hangs the command up."""
    script = (
        "import os,sys,time; from pathlib import Path; from hub_teams import signin_term\n"
        "t = signin_term.Terminal(['sleep', '60'], dict(os.environ), Path.home())\n"
        "print(t.proc.pid, flush=True); time.sleep(60)"
    )
    root = Path(__file__).resolve().parents[2]
    parent = subprocess.Popen([sys.executable, "-c", script], cwd=root, stdout=subprocess.PIPE, text=True)  # fmt: skip
    try:
        assert parent.stdout
        child = int(parent.stdout.readline())
        time.sleep(0.5)  # it makes its session first
        assert alive(child)
        parent.send_signal(signal.SIGKILL)
        parent.wait(timeout=5)
        assert wait_for(lambda: not alive(child))
    finally:
        parent.kill()


def test_the_command_carries_its_own_time_limit(tmp_path):
    term = signin_term.Terminal(["sleep", "60"], dict(os.environ), tmp_path, limit_s=1)
    try:
        assert wait_for(lambda: term.code() == -signal.SIGALRM, 10)
    finally:
        term.end()


def test_two_for_one_account_and_an_account_nobody_has(box):
    to_link(box)
    box.hub.tap("A2")
    step_until(box, lambda: "failed" in box.hub.states("A2"))
    assert box.hub.last()["error"] == signin_flow.SAY_BUSY
    box.hub.tap("A3", "claude-zz")
    step_until(box, lambda: "failed" in box.hub.states("A3"))
    assert box.hub.last()["error"] == signin_flow.SAY_UNKNOWN
    assert not (box.home / ".claude-zz").exists()
    assert box.flow.open["A1"].state == "link"


@pytest.mark.parametrize("state", ["starting", "link"])
def test_cancel_and_sign_in_again_within_one_poll_starts_the_new_one(box, state):
    if state == "link":
        to_link(box)
    else:
        box.hub.tap()
        box.flow.step()
    box.hub.attempts.clear()  # cancelled (or the hub restarted) ...
    box.hub.tap("B")  # ... and tapped again before the host asked
    step_until(box, lambda: box.hub.states("B") == ["link"])
    assert list(box.flow.open) == ["B"]


def test_a_refused_code_is_a_failure_even_when_the_old_login_has_no_end_date(box):
    box.login.write_text('{"loggedIn": true, "authMethod": "claude.ai", "email": "owner@example.com", "orgId": "org-1"}')  # fmt: skip
    to_link(box)
    box.hub.paste("wrong#1")
    step_until(box, lambda: not box.flow.open)
    assert box.hub.last() == {"state": "failed", "error": signin_flow.SAY_REFUSED}


def test_after_a_restart_of_the_host_an_open_attempt_is_closed_with_the_reason(box):
    box.hub.tap()
    box.hub.attempts["A1"]["want"] = "wait"
    step_until(box, lambda: not box.hub.attempts)
    assert box.hub.last() == {"state": "failed", "error": signin_flow.SAY_RESTARTED}


def test_a_hub_that_is_away_gets_the_result_later(box):
    to_link(box)
    box.hub.paste("wrong#1")
    box.hub.down_after = "checking"  # on a busy machine the refusal comes within the same step: no time to take it away by hand
    step_until(box, lambda: box.flow.open["A1"].state == "failed")
    assert box.hub.down
    assert box.hub.states() == ["link", "checking"]
    box.hub.down = False
    step_until(box, lambda: not box.flow.open)
    assert box.hub.states() == ["link", "checking", "failed"]


def test_the_accounts_in_the_health_report_name_nobody(box):
    box.flow.names = lambda: {"main": "@home"}
    [row] = box.flow.report()
    assert set(row) == {"account", "name", "signed_in", "first_end", "last_end"}
    assert (row["account"], row["name"], row["signed_in"]) == ("main", "@home", True)
    first, last = (datetime.fromisoformat(row[k]) for k in ("first_end", "last_end"))
    assert last - first == signins.WINDOW
    assert "owner@" not in repr(box.flow.report())


def test_a_folder_never_signed_in_can_be_signed_in_from_the_hub(box):
    new = box.home / ".claude-new"
    new.mkdir()
    (new / ".claude.json").write_text("{}")
    (box.home / ".claude-someothertool").mkdir()
    assert [(r["account"], r["signed_in"]) for r in box.flow.report()] == [("claude-new", False), ("main", True)]  # fmt: skip
    assert signins.labels({}) == ["main"]  # never warned about
    to_link(box, "claude-new")
    box.hub.paste(CODE)
    step_until(box, lambda: "restarting" in box.hub.states())
    assert json.loads((new / "fake-login.json").read_text())["loggedIn"]


# ------------------------------------------------------------------ the whole way on the real supervisor, real tmux


def fail_on_login(rig, agent: str) -> None:
    sid = rig.spec().member(agent).session_id
    folder = rig.projects / "p"
    folder.mkdir(exist_ok=True)
    row = {"type": "assistant", "error": "authentication_failed", "isApiErrorMessage": True, "timestamp": datetime.now(UTC).isoformat()}  # fmt: skip
    (folder / f"{sid}.jsonl").write_text(json.dumps(row) + "\n")


def pane_pid(rig, agent: str) -> int | None:
    spec = rig.spec()
    return rig.tmux.pane_pid(spec.tmux_session, spec.member(agent).window)


@pytest.fixture
def signed(rig, tmp_path, monkeypatch):
    """A running team, a stored login about to end, and the hub's half, all wired into the real supervisor."""
    assert rig.provision().ok
    s = rig.spec()
    assert wait_for(lambda: all(rig.launcher.member_alive(s, m) for m in s.members))
    home = tmp_path / "owner"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    store(home)
    hub = Hub()
    rig.hub.signins, rig.hub.signin_state = hub.signins, hub.signin_state
    rig.sup.signin.claude = lambda: str(FAKE)
    yield SimpleNamespace(hub=hub, flow=rig.sup.signin, logged=rig.events)
    rig.sup.signin.close()


def sign_in(rig, signed) -> dict[str, Any]:
    signed.hub.tap()
    step_until(signed, lambda: signed.hub.states() == ["link"])
    signed.hub.paste(CODE)
    step_until(signed, lambda: "restarting" in signed.hub.states())
    rig.sup.await_runs(0)  # the main loop's part
    step_until(signed, lambda: not signed.flow.open)
    assert signed.hub.states() == ["link", "checking", "restarting", "done"]
    return signed.hub.last()


@needs_tmux
def test_a_member_that_stopped_on_the_login_is_restarted_and_rung(rig, signed):
    fail_on_login(rig, rig.eng)
    was = pane_pid(rig, rig.eng), pane_pid(rig, rig.lead)
    done = sign_in(rig, signed)
    assert (done["back"], done["not_back"]) == ([rig.eng], [])
    assert pane_pid(rig, rig.eng) != was[0]  # a new process
    assert pane_pid(rig, rig.lead) == was[1]  # it never failed: left alone
    assert wait_for(lambda: any("read_inbox" in x for x in rig.messages(rig.eng)))


@needs_tmux
def test_a_busy_one_is_left_and_named(rig, signed):
    fail_on_login(rig, rig.eng)
    rig.busy(rig.eng)
    spec = rig.spec()
    window = spec.member(rig.eng).window
    assert wait_for(lambda: "esc to interrupt" in rig.tmux.pane(spec.tmux_session, window))
    was = pane_pid(rig, rig.eng)
    done = sign_in(rig, signed)
    assert (done["back"], done["not_back"]) == ([], [rig.eng])
    assert pane_pid(rig, rig.eng) == was


def always_on(tmp_path, monkeypatch, *names: str) -> None:
    """Their newest transcript ends in a login failure."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_ACCOUNTS_FILE", raising=False)
    for name in names:
        reply(tmp_path, name, "2026-12-30T10:00:00Z", error="authentication_failed")


def reply(tmp_path: Path, name: str, at: str, file: str = "s", **more: Any) -> None:
    slug = "".join(c if c.isalnum() else "-" for c in str(tmp_path / name))
    folder = tmp_path / ".claude" / "projects" / slug
    folder.mkdir(parents=True, exist_ok=True)
    row = {"type": "assistant", "timestamp": at, **more}
    (folder / f"{file}.jsonl").write_text(json.dumps(row) + "\n")
    os.utime(folder / f"{file}.jsonl", (time.time() + len(file), time.time() + len(file)))


LIBRARIAN_HOME, JARVIS_HOME = ".agent-infra/librarian", "Jarvis/orchestrator"


class Box2:
    """The always-on agents: a fake tmux and a fake `run`. Nothing here touches a real session or service."""

    def __init__(self, supervised: bool = True):
        self.sessions = {"librarian", "jarvis-orch"}
        self.ran: list[str] = []
        self.typed: list[str] = []
        self.killed: list[str] = []
        self.sent: list[tuple[str, str]] = []  # what the standing check told
        self.now = datetime(2026, 12, 31, tzinfo=UTC).timestamp()
        self.supervised = supervised
        tmux = SimpleNamespace(
            has_session=lambda s: s in self.sessions,
            session_pane=lambda s, n, styled=False: "> \n",
            session_type=lambda s, text: self.typed.append(s) or "",
            kill_session=lambda s: self.killed.append(s) or self.sessions.discard(s),
            sleep=lambda s: None,
        )
        self.sup: Any = SimpleNamespace(
            reg=SimpleNamespace(slugs=lambda: []),
            t=tmux,
            clock=lambda: self.now,
            log=lambda *a, **kw: None,
        )

    def run(self, args, **kw):
        if args[0] == "launchctl":
            state = "state = running" if self.supervised else "state = spawn scheduled"
            return SimpleNamespace(returncode=0, stdout=state)
        self.ran.append(args[-1])
        return SimpleNamespace(returncode=0, stdout="")


@pytest.fixture
def empty_box(monkeypatch):
    monkeypatch.setattr(signin_restart.identity, "input_is_empty", lambda pane: True)


def test_the_librarian_is_restarted_by_its_own_script(tmp_path, monkeypatch, empty_box):
    always_on(tmp_path, monkeypatch, LIBRARIAN_HOME)
    b = Box2()
    assert signin_restart.restart(b.sup, "claude-b", b.run) == ([], [], None)
    assert signin_restart.restart(b.sup, "main", b.run) == (["librarian"], [], None)
    assert b.ran == ["stop", "start"] and b.typed == ["librarian"]
    b.ran.clear()
    b.sessions.discard("librarian")  # someone stopped it on purpose
    assert signin_restart.restart(b.sup, "main", b.run) == ([], [], None) and b.ran == []


def test_jarvis_is_back_only_once_a_turn_of_it_has_worked(tmp_path, monkeypatch, empty_box):
    always_on(tmp_path, monkeypatch, JARVIS_HOME)
    b = Box2()
    back, not_back, later = signin_restart.restart(b.sup, "main", b.run)
    assert (back, not_back, b.killed) == ([], [], ["jarvis-orch"]) and later
    assert later() is None and b.typed == []  # its supervisor has not started it again yet
    b.sessions.add("jarvis-orch")
    assert later() is None and later() is None and b.typed == ["jarvis-orch"]  # rung once
    reply(tmp_path, JARVIS_HOME, "2026-12-31T00:01:00Z", file="new")
    assert later() == (["jarvis-orch"], [], "Jarvis was restarted with a new conversation.")


@pytest.mark.parametrize(
    ("then", "why"),
    [("still out", signin_restart.SAY_JARVIS_OUT), ("silent", signin_restart.SAY_JARVIS_UNSEEN)],
)
def test_a_jarvis_not_seen_working_is_not_back(tmp_path, monkeypatch, empty_box, then, why):
    always_on(tmp_path, monkeypatch, JARVIS_HOME)
    b = Box2()
    _, _, later = signin_restart.restart(b.sup, "main", b.run)
    assert later
    if then == "still out":
        reply(tmp_path, JARVIS_HOME, "2026-12-31T00:01:00Z", file="new", error="authentication_failed")  # fmt: skip
    else:
        b.now += signin_restart.JARVIS_WAIT_S + 1
    assert later() == ([], ["jarvis-orch"], why)


@pytest.mark.parametrize("case", ["typed", "busy", "no supervisor"])
def test_a_jarvis_in_use_or_unsupervised_is_not_ended(tmp_path, monkeypatch, empty_box, case):
    always_on(tmp_path, monkeypatch, JARVIS_HOME)
    b = Box2(supervised=case != "no supervisor")
    if case == "typed":
        monkeypatch.setattr(signin_restart.identity, "input_is_empty", lambda pane: False)
    if case == "busy":
        monkeypatch.setattr(signin_restart.policies, "pane_busy", lambda pane: True)
    _, _, later = signin_restart.restart(b.sup, "main", b.run)
    assert later
    back, not_back, why = later() or ([], [], "")
    assert (back, not_back) == ([], ["jarvis-orch"]) and why.startswith("Jarvis was not restarted")
    assert b.killed == []


def test_a_jarvis_that_still_works_or_is_on_the_other_account_is_left_alone(tmp_path, monkeypatch, empty_box):  # fmt: skip
    always_on(tmp_path, monkeypatch)
    reply(tmp_path, JARVIS_HOME, "2026-12-30T10:00:00Z")  # its last turn was fine
    b = Box2()
    assert signin_restart.restart(b.sup, "main", b.run) == ([], [], None)
    reply(tmp_path, JARVIS_HOME, "2026-12-30T10:00:00Z", error="authentication_failed")
    assert signin_restart.restart(b.sup, "claude-b", b.run) == ([], [], None)
    assert b.killed == [] and b.typed == []


def test_the_flow_says_done_only_when_the_slow_one_is_known(box):
    to_link(box)
    box.hub.paste(CODE)
    step_until(box, lambda: "restarting" in box.hub.states())
    answers = [None, (["jarvis-orch"], [], signin_restart.SAY_JARVIS_BACK)]
    calls = []

    def restart(label):
        calls.append(label)
        return ["a"], [], lambda: answers.pop(0)

    box.flow.run_restarts(restart)
    box.flow.step()
    assert "done" not in box.hub.states()
    box.flow.run_restarts(restart)
    step_until(box, lambda: not box.flow.open)
    assert calls == ["main"]  # the agents are restarted once
    done = box.hub.last()
    assert (done["back"], done["error"]) == (["a", "jarvis-orch"], signin_restart.SAY_JARVIS_BACK)


# ------------------------------------------------------------------ the standing check (early sign-in, made by hand, busy)


def ledger_status(days: float) -> signins.Status:
    return signins.Status(True, datetime(2027, 1, 1, tzinfo=UTC) + timedelta(days=days))


def at(b: "Box2", seconds: float) -> str:
    return datetime.fromtimestamp(b.now + seconds, UTC).isoformat()


def watched(tmp_path: Path, b: "Box2") -> signin_watch.Watch:
    """A supervisor's standing check over the fake always-on agents, and what it told Ayman."""
    watch = signin_watch.Watch(tmp_path, lambda: b.now)
    b.sent = []
    b.sup.signin_watch, b.sup.host, b.sup.account_names = watch, "mini", {}
    b.sup.api = SimpleNamespace(send_dm=lambda to, line, data: b.sent.append((to, line)))
    return watch


def later_step(b: "Box2", watch: signin_watch.Watch, seconds: float = 61) -> None:
    b.now += seconds
    watch.step(b.sup, b.run)


def test_early_sign_in_and_the_failure_days_later_brings_jarvis_back_by_itself(tmp_path, monkeypatch, empty_box):  # fmt: skip
    always_on(tmp_path, monkeypatch)
    b = Box2()
    watch = watched(tmp_path, b)
    watch.ledger.see("main", ledger_status(2))
    watch.ledger.see("main", ledger_status(30))  # signed in early, by hand in a terminal
    later_step(b, watch)
    assert b.killed == []  # everything still works: nothing is restarted
    b.now += 3 * 86400
    reply(tmp_path, JARVIS_HOME, at(b, 0), error="authentication_failed")
    watch = watched(tmp_path, b)  # the supervisor was restarted in between
    later_step(b, watch)
    assert b.killed == ["jarvis-orch"] and b.sent == []
    later_step(b, watch)
    assert b.killed == ["jarvis-orch"]  # no turn of it yet: not again
    b.sessions.add("jarvis-orch")
    later_step(b, watch)
    reply(tmp_path, JARVIS_HOME, at(b, 1), file="fails", error="authentication_failed")
    later_step(b, watch)
    later_step(b, watch)
    assert b.killed == ["jarvis-orch"]  # one restart for one renewal
    [(to, line)] = b.sent  # and said once
    assert to == "ayman" and "jarvis-orch" in line and "not restarted again" in line


def test_without_a_renewal_nothing_is_restarted(tmp_path, monkeypatch, empty_box):
    always_on(tmp_path, monkeypatch, JARVIS_HOME)
    b = Box2()
    watch = watched(tmp_path, b)
    watch.ledger.see("main", ledger_status(2))
    later_step(b, watch)
    watch.ledger.see("main", signins.Status(False, None))
    later_step(b, watch)
    assert b.killed == [] and b.sent == []
    watch.ledger.see("main", ledger_status(2))  # signed in again after being out: a renewal
    later_step(b, watch)
    assert b.killed == ["jarvis-orch"]


def test_one_that_was_busy_is_tried_again_when_it_is_free(tmp_path, monkeypatch, empty_box):
    always_on(tmp_path, monkeypatch, JARVIS_HOME)
    b = Box2()
    watch = watched(tmp_path, b)
    watch.ledger.noted("main", ledger_status(30))
    monkeypatch.setattr(signin_restart.policies, "pane_busy", lambda pane: True)
    later_step(b, watch)
    assert b.killed == []
    monkeypatch.setattr(signin_restart.policies, "pane_busy", lambda pane: False)
    later_step(b, watch)
    assert b.killed == ["jarvis-orch"]


def test_the_adopted_teams_own_member_is_brought_back_days_after_an_early_sign_in(tmp_path, monkeypatch):  # fmt: skip
    monkeypatch.setenv("HOME", str(tmp_path))
    rig = adopted.Rig(tmp_path)
    assert rig.prov.create("RUN1", adopted.payload(rig.home)).ok
    spec = rig.reg.load("agent-hub")[0]  # type: ignore[index]
    member = spec.member(adopted.E1)
    sid = "11111111-2222-3333-4444-555555555555"
    identity.write_record(launcher.member_dir(spec, member), sid, "hook", time.time())
    projects = tmp_path / ".claude" / "projects"
    (projects / "p").mkdir(parents=True)
    now = [time.time()]
    sup = TeamSupervisor("mini", rig.hub, rig.reg, rig.launcher, rig.prov, rig.tmux, tmp_path / "usage.json", projects, (tmp_path,), clock=lambda: now[0], log=lambda e, k: None)  # type: ignore[arg-type]  # fmt: skip
    restored: list[tuple[str, str]] = []
    free = [False]
    monkeypatch.setattr(sup.launcher, "restore_member", lambda s, m, session: restored.append((m.agent_id, session)) or True)  # fmt: skip
    monkeypatch.setattr(sup.launcher, "settle_member", lambda *a, **kw: True)
    monkeypatch.setattr(sup.launcher, "token_available", lambda s, m: True)
    monkeypatch.setattr(sup, "_free_to_type", lambda s, m: free[0])
    monkeypatch.setattr(sup, "_tell", lambda *a, **kw: None)
    sup.signin_watch.ledger.noted("main", ledger_status(30))

    def step() -> None:
        now[0] += 61
        sup.signin_watch.step(sup)

    step()
    assert restored == []  # it works: left alone
    row = {"type": "assistant", "error": "authentication_failed", "timestamp": datetime.fromtimestamp(now[0] + 3 * 86400, UTC).isoformat()}  # fmt: skip
    (projects / "p" / f"{sid}.jsonl").write_text(json.dumps(row) + "\n")
    now[0] += 3 * 86400
    step()
    assert restored == []  # busy, or something typed
    free[0] = True
    step()
    step()
    assert restored == [(adopted.E1, sid)]  # same conversation, once


# ------------------------------------------------------------------ a restart that did not bring the agent back


def later_than_the_limit(b: "Box2", watch: signin_watch.Watch) -> None:
    later_step(b, watch, signin_watch.NOT_BACK_S + 1)
    later_step(b, watch)


def test_the_renewal_is_recorded_before_the_restarts_can_start(box):
    states: list[str] = []
    box.flow.renewed = lambda label, status: states.append(box.flow.open["A1"].state)
    to_link(box)
    box.hub.paste(CODE)
    step_until(box, lambda: "restarting" in box.hub.states())
    assert states == ["checking"]


@pytest.mark.parametrize("how", ["the script fails", "no session comes"])
def test_a_librarian_that_did_not_come_back_is_said_once(tmp_path, monkeypatch, empty_box, how):
    always_on(tmp_path, monkeypatch, LIBRARIAN_HOME)
    b = Box2()
    watch = watched(tmp_path, b)
    watch.ledger.noted("main", ledger_status(30))

    def run(args, **kw):
        if args[-1] == "stop":
            b.sessions.discard("librarian")
        failed = how == "the script fails" and args[-1] == "start"
        return SimpleNamespace(returncode=1 if failed else 0, stdout="")

    b.run = run  # type: ignore[method-assign]
    later_step(b, watch)
    assert b.sent == []
    later_than_the_limit(b, watch)
    later_than_the_limit(b, watch)
    [(to, line)] = b.sent
    assert to == "ayman" and "librarian" in line and "has not worked" in line


def test_a_jarvis_that_never_comes_up_is_said_and_one_that_works_is_not(tmp_path, monkeypatch, empty_box):  # fmt: skip
    always_on(tmp_path, monkeypatch, JARVIS_HOME)
    b = Box2()
    watch = watched(tmp_path, b)
    watch.ledger.noted("main", ledger_status(30))
    later_step(b, watch)
    assert b.killed == ["jarvis-orch"]
    later_than_the_limit(b, watch)
    assert len(b.sent) == 1 and "jarvis-orch" in b.sent[0][1]

    other = tmp_path / "other"
    other.mkdir()
    always_on(other, monkeypatch, JARVIS_HOME)
    b = Box2()
    watch = watched(other, b)
    watch.ledger.noted("main", ledger_status(30))
    later_step(b, watch)
    reply(other, JARVIS_HOME, at(b, 30), file="new")
    later_step(b, watch)
    later_than_the_limit(b, watch)
    assert b.sent == []


@pytest.mark.parametrize("started", [True, False])
def test_an_adopted_member_not_working_after_its_restart_is_said(tmp_path, monkeypatch, started):
    monkeypatch.setenv("HOME", str(tmp_path))
    rig = adopted.Rig(tmp_path)
    assert rig.prov.create("RUN1", adopted.payload(rig.home)).ok
    spec = rig.reg.load("agent-hub")[0]  # type: ignore[index]
    sid = "11111111-2222-3333-4444-555555555555"
    identity.write_record(launcher.member_dir(spec, spec.member(adopted.E1)), sid, "hook", time.time())  # fmt: skip
    projects = tmp_path / ".claude" / "projects"
    (projects / "p").mkdir(parents=True)
    now = [time.time()]
    sup = TeamSupervisor("mini", rig.hub, rig.reg, rig.launcher, rig.prov, rig.tmux, tmp_path / "usage.json", projects, (tmp_path,), clock=lambda: now[0], log=lambda e, k: None)  # type: ignore[arg-type]  # fmt: skip
    monkeypatch.setattr(sup.launcher, "restore_member", lambda *a: started)
    monkeypatch.setattr(sup.launcher, "settle_member", lambda *a, **kw: True)
    monkeypatch.setattr(sup.launcher, "token_available", lambda s, m: True)
    monkeypatch.setattr(sup, "_free_to_type", lambda s, m: True)
    monkeypatch.setattr(sup, "_tell", lambda *a, **kw: None)
    sup.signin_watch.ledger.noted("main", ledger_status(30))
    row = {"type": "assistant", "error": "authentication_failed", "timestamp": datetime.fromtimestamp(now[0] - 60, UTC).isoformat()}  # fmt: skip
    (projects / "p" / f"{sid}.jsonl").write_text(json.dumps(row) + "\n")

    def step(seconds: float) -> None:
        now[0] += seconds
        sup.signin_watch.step(sup)

    step(61)
    step(signin_watch.NOT_BACK_S + 1)
    step(61)
    [(to, line, _)] = rig.hub.dms
    assert to == "ayman" and adopted.E1 in line and "has not worked" in line


@pytest.mark.parametrize("record", ["removed from its team", "written without a team"])
def test_a_record_nobody_can_follow_is_closed_once(tmp_path, monkeypatch, record):
    monkeypatch.setenv("HOME", str(tmp_path))
    rig = adopted.Rig(tmp_path)
    assert rig.prov.create("RUN1", adopted.payload(rig.home)).ok
    events: list[str] = []
    watch = signin_watch.Watch(tmp_path, lambda: 10_000.0)
    sup: Any = SimpleNamespace(reg=rig.reg, log=lambda e, **kw: events.append(e))
    entry: dict[str, Any] = {"renewed": 1.0, "at": 2.0}
    if record == "removed from its team":
        entry["team"] = "agent-hub"
    watch.ledger.file.write_text(json.dumps({"accounts": {}, "agents": {"gone-one": entry}}))
    watch._follow(sup)  # noqa: SLF001
    watch._follow(sup)  # noqa: SLF001
    assert events == ["signin_follow_closed"] and watch.ledger.unproven() == {}
