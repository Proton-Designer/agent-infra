# ruff: noqa: F811
"""TEAMS-STOP-RESUME: Stop really closes everything (checked by process, stragglers killed by pid, loud when one stays), and Resume of a
stopped team brings the same members back. Real tmux with the fake claude, as the engine tests."""

import signal
import subprocess

import pytest

from hub_teams import launcher
from tests.hub_teams.test_engine import needs_tmux, rig, wait_for  # noqa: F401


def run(rig, action, rid):
    rig.hub.payloads[rid] = rig.payload(rid, action=action)
    rig.hub.requested.append({"id": rid, "action": action})
    rig.sup.tick()


def team_processes(rig, spec):
    return rig.launcher.stragglers(spec)


def stubborn(sid: str) -> subprocess.Popen:
    """A process of the team that ignores the hang-up and the polite kill, as a stuck claude might."""
    return subprocess.Popen(
        [
            "bash",
            "-c",
            "trap '' HUP TERM; while :; do sleep 1; done",
            "stuck-claude",
            "--resume",
            sid,
        ]  # fmt: skip
    )


@needs_tmux
def test_stop_leaves_no_process_of_the_team_and_kills_a_straggler_by_pid(rig):
    assert rig.provision().ok
    s = rig.spec()
    assert wait_for(lambda: all(rig.launcher.member_alive(s, m) for m in s.members))
    assert team_processes(rig, s)  # the members' claude and launch.sh are there to be found
    straggler = stubborn(s.members[0].session_id)
    try:
        assert wait_for(lambda: any(p == straggler.pid for p, _ in team_processes(rig, s)))
        run(rig, "stop", "S1")
        assert rig.hub.finished[-1] == ("S1", "succeeded", "stopped", "")
        assert not rig.tmux.has_session(s.tmux_session)
        assert team_processes(rig, s) == []  # by process check, not by the tmux answer
        assert straggler.wait(timeout=5) == -signal.SIGKILL  # it ignored TERM, so it was killed
    finally:
        straggler.kill()


@needs_tmux
def test_stop_spares_a_process_that_only_names_a_file_in_a_member_folder(rig):
    assert rig.provision().ok
    s = rig.spec()
    assert wait_for(lambda: all(rig.launcher.member_alive(s, m) for m in s.members))
    note = str(launcher.member_dir(s, s.members[0])) + "/NOTES.md"
    editor = subprocess.Popen(  # an editor / rsync / git naming a member file
        ["bash", "-c", "sleep 30", "vim-like-editor", note]
    )
    try:
        assert editor.pid not in [p for p, _ in team_processes(rig, s)]
        run(rig, "stop", "S0")
        assert rig.hub.finished[-1] == ("S0", "succeeded", "stopped", "")
        assert editor.poll() is None  # still alive: Stop did not touch it
    finally:
        editor.kill()
        editor.wait(timeout=5)


@needs_tmux
def test_a_stop_that_leaves_something_running_fails_loudly_and_the_team_is_not_stopped(
    rig, monkeypatch
):
    assert rig.provision().ok
    s = rig.spec()
    assert wait_for(lambda: all(rig.launcher.member_alive(s, m) for m in s.members))
    straggler = stubborn(s.members[0].session_id)
    monkeypatch.setattr(launcher, "STOP_GRACE_S", 0.4)
    monkeypatch.setattr(rig.launcher, "kill", lambda pid, sig: None)  # nothing can be killed
    try:
        assert wait_for(lambda: any(p == straggler.pid for p, _ in team_processes(rig, s)))
        run(rig, "stop", "S2")
        rid, state, team_status, said = rig.hub.finished[-1]
        assert (rid, state, team_status) == ("S2", "failed", "running")  # still up: Stop stays
        assert str(straggler.pid) in said and "still running" in said
        assert rig.reg.status(rig.slug) == "running"  # never "stopped" while something runs
        with pytest.raises(launcher.StopIncomplete):
            rig.launcher.stop(s)
    finally:
        straggler.kill()
        straggler.wait(timeout=5)


@needs_tmux
def test_resume_of_a_stopped_team_brings_the_same_members_back(rig):
    assert rig.provision().ok
    s = rig.spec()
    assert wait_for(lambda: all(rig.launcher.member_alive(s, m) for m in s.members))
    ids = {m.agent_id: m.session_id for m in s.members}
    before = {
        m.agent_id: rig.team_file(f"starts-{m.agent_id}.log").read_text().split() for m in s.members
    }
    run(rig, "stop", "S3")
    assert rig.reg.status(rig.slug) == "stopped" and team_processes(rig, s) == []
    run(rig, "resume", "R3")  # the button of a stopped team posts this
    assert rig.hub.finished[-1] == ("R3", "succeeded", "running", "")
    assert rig.reg.status(rig.slug) == "running"
    assert wait_for(lambda: all(rig.launcher.member_alive(s, m) for m in s.members))
    again = rig.spec()
    assert {
        m.agent_id: m.session_id for m in again.members
    } == ids  # same sessions, same identities
    assert wait_for(
        lambda: all(
            len(rig.team_file(f"starts-{a}.log").read_text().split()) > len(b)
            for a, b in before.items()
        )
    )


@needs_tmux
def test_a_restarted_supervisor_brings_a_console_made_team_s_bin_up_to_date(rig):
    """A team made in the console (not adopted) gets the current agent-job, hook and gates when the supervisor starts after a deploy,
    not only the copies it was launched with."""
    from hub_teams.supervisor import TeamSupervisor

    assert rig.provision().ok
    s = rig.spec()
    assert not s.adopted
    job = s.team_dir / "bin" / "agent-job"
    hook = s.team_dir / "bin" / launcher.HOOK_SRC.name
    rig.sup.tick()  # this supervisor's start: the team's bin is current
    current_job, current_hook = job.read_bytes(), hook.read_bytes()
    job.write_text("#!/usr/bin/env python3\n# the copy from launch day\n")
    hook.write_text("# old hook\n")
    rig.sup.tick()
    assert job.read_text().endswith("launch day\n")  # the SAME process does not rewrite every tick
    restarted = TeamSupervisor(
        "mini", rig.hub, rig.reg, rig.launcher, rig.prov, rig.tmux, rig.usage, rig.projects, (rig.tmp,),
        clock=lambda: rig.now, log=lambda e, k: rig.events.append((e, k)),
    )  # fmt: skip
    restarted.tick()
    assert job.read_bytes() == current_job == launcher.JOBS_SRC.read_bytes()
    assert hook.read_bytes() == current_hook
    assert ("bin_refreshed", {"team": rig.slug}) in rig.events


@needs_tmux
def test_a_hook_is_replaced_by_rename_never_rewritten_in_place(rig):
    """A member may be running a gate while it is refreshed: the old file must stay whole (new inode), never truncated in place."""
    assert rig.provision().ok
    spec = rig.spec()
    b = spec.team_dir / "bin"
    gate = b / "forbidden-ops-gate.sh"
    gate.write_text("#!/bin/bash\n# old gate, still being read by a running member\n")
    before = gate.stat().st_ino
    with gate.open("rb") as running:  # a member's bash has the old script open
        launcher.install_bin(spec)
        assert running.read().endswith(
            b"still being read by a running member\n"
        )  # it reads the old file whole
    assert gate.stat().st_ino != before  # replaced by rename
    assert gate.read_bytes() == (launcher.ASSETS / "forbidden-ops-gate.sh").read_bytes()
    assert not list(b.glob(".*.tmp"))  # no temp file left behind


@needs_tmux
def test_a_bin_that_cannot_be_refreshed_never_stops_the_team_s_supervision(rig, monkeypatch):
    assert rig.provision().ok
    s = rig.spec()

    def broken(spec):
        raise PermissionError("read-only bin")

    monkeypatch.setattr(launcher, "install_bin", broken)
    rig.sup.tick()
    rig.sup.tick()
    failed = [k for e, k in rig.events if e == "bin_refresh_failed"]
    assert len(failed) == 1 and failed[0]["team"] == rig.slug  # logged once, not retried every tick
    assert not [k for e, k in rig.events if e == "team_error"]  # the rest of supervise() still ran
    assert s.team_dir.is_dir()
