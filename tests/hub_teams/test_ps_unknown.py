"""PS-UNKNOWN: a `ps` that fails, times out or prints garbage is "not known", never "nothing runs": a stop, an archive or a restart
says it could not check."""

import subprocess

import pytest

from hub_teams import launcher
from tests.hub_teams.test_engine import Rig, needs_tmux


class Kill:
    """Stands in for subprocess.run: what `ps` does."""

    def __init__(self, returncode: int = 0, stdout: str = "", error: Exception | None = None):
        self.returncode, self.stdout, self.error = returncode, stdout, error

    def __call__(self, args, **kw):
        if self.error:
            raise self.error
        return subprocess.CompletedProcess(args, self.returncode, self.stdout, "")


@pytest.mark.parametrize(
    "ps",
    [
        Kill(error=OSError("no ps")),
        Kill(error=subprocess.TimeoutExpired("ps", 20)),
        Kill(returncode=1, stdout="  1 /sbin/launchd\n"),
        Kill(stdout=""),
        Kill(stdout="ps: illegal option\nusage: ps [-AaCc]\n"),
    ],
    ids=["fails", "times-out", "exit-1", "empty", "garbage"],
)
def test_a_ps_that_does_not_say_is_not_known(monkeypatch, ps):
    monkeypatch.setattr(launcher.subprocess, "run", ps)
    assert launcher.list_processes() is None


def test_a_ps_that_works_lists_the_processes(monkeypatch):
    monkeypatch.setattr(
        launcher.subprocess, "run", Kill(stdout="  1 /sbin/launchd\n 42 claude --x\n")
    )
    assert launcher.list_processes() == [(1, "/sbin/launchd"), (42, "claude --x")]


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setenv("TEAMS_TRASH_DIR", str(tmp_path / "trash"))
    r = Rig(tmp_path)
    yield r
    r.stop()


def answers(rig, *what):
    """The launcher's `ps` gives these in turn, then the last one for ever; returns the calls made."""
    calls: list[int] = []

    def ps():
        calls.append(1)
        return what[min(len(calls), len(what)) - 1]

    rig.launcher.procs = ps
    return calls


@needs_tmux
def test_a_stop_that_cannot_check_says_so_and_tries_once_more(rig):
    assert rig.provision().ok
    spec = rig.spec()
    calls = answers(rig, None)
    for stop in (
        lambda: rig.launcher.stop(spec),
        lambda: rig.launcher.stop_member(spec, spec.members[0]),
    ):
        calls.clear()
        with pytest.raises(launcher.StopIncomplete, match="could not check what is still running"):
            stop()
        assert len(calls) == 2
    with pytest.raises(launcher.NotChecked):
        rig.sup.stop_team(spec)
    assert rig.reg.status(rig.slug) != "stopped"


@needs_tmux
def test_one_failed_ps_is_retried_and_the_stop_goes_through(rig):
    assert rig.provision().ok
    calls = answers(rig, None, [(1, "/sbin/launchd")])
    rig.launcher.stop(rig.spec())
    assert len(calls) == 2


@needs_tmux
def test_an_archive_that_cannot_check_fails_at_stop_and_removes_nothing(rig):
    from hub_teams.teardown import Teardown

    assert rig.provision().ok
    answers(rig, None)
    td = Teardown(rig.hub, rig.store, rig.launcher, rig.reg, (rig.tmp,), today=lambda: "20261124")
    out = td.run("ARCH1", rig.slug)
    assert not out.ok and out.failed_step == "stop" and "could not check" in out.detail
    assert rig.lead in rig.hub.agents and (rig.home / ".agent-team").exists()


@needs_tmux
def test_a_session_is_not_free_when_ps_did_not_say(rig):
    assert rig.provision().ok
    spec = rig.spec()
    m = spec.members[1]
    assert "could not check" in rig.sup._session_in_use(spec, m, m.session_id, [])


QUIET = [(1, "/sbin/launchd")]


def alive(rig):
    return [rig.launcher.member_alive(rig.spec(), m) for m in rig.spec().members]


@needs_tmux
def test_a_member_stop_that_could_not_check_is_not_undone(rig):
    assert rig.provision().ok
    spec = rig.spec()
    m = spec.members[1]
    answers(rig, None)
    with pytest.raises(launcher.NotChecked):
        rig.sup.stop_member(spec, m)
    for ps in (None, QUIET, QUIET):
        answers(rig, ps)
        rig.sup.tick()
        mem = rig.reg.memory(rig.slug)
        assert m.agent_id in mem["stopped_members"] and not alive(rig)[1]
    assert mem["unchecked_members"] == []


@needs_tmux
def test_a_team_stop_that_could_not_check_is_checked_again_and_nothing_comes_back(rig):
    assert rig.provision().ok
    answers(rig, None)
    with pytest.raises(launcher.NotChecked):
        rig.sup.stop_team(rig.spec())
    rig.sup.tick()
    assert rig.reg.status(rig.slug) == "running" and not any(alive(rig))
    answers(rig, QUIET)
    rig.sup.tick()
    assert rig.reg.status(rig.slug) == "stopped" and not any(alive(rig))
    assert "stop_unchecked" not in rig.reg.memory(rig.slug)


@needs_tmux
def test_a_check_that_finds_it_running_drops_the_stop(rig):
    assert rig.provision().ok
    spec = rig.spec()
    m = spec.members[1]
    answers(rig, None)
    with pytest.raises(launcher.NotChecked):
        rig.sup.stop_member(spec, m)
    rig.launcher.kill = lambda pid, sig: None  # the rows below are made up: signal nothing
    answers(rig, [(999_999, f"claude --session-id {m.session_id}")])
    rig.sup._check_stops(spec)
    mem = rig.reg.memory(rig.slug)
    assert m.agent_id not in mem["stopped_members"] + mem["unchecked_members"]
