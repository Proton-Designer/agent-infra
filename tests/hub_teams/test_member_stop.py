# ruff: noqa: F811
"""TEAMS-MEMBER-STOP: Stop closes ONE member (window and processes, checked by process), the others keep running; the supervisor does not
restart it as a crash; Resume brings the same session back. Real tmux with the fake claude, as the engine tests."""

import subprocess

from hub_teams import launcher
from tests.hub_teams.test_engine import needs_tmux, rig, wait_for  # noqa: F401


def run(rig, action, rid, member):
    rig.hub.payloads[rid] = rig.payload(rid, action=action)
    rig.hub.payloads[rid]["run"]["options"] = {"member": member}
    rig.hub.requested.append({"id": rid, "action": action})
    rig.sup.tick()


def up(rig, s):
    return {m.agent_id: rig.launcher.member_alive(s, m) for m in s.members}


@needs_tmux
def test_stopping_one_member_leaves_the_others_running_and_it_is_not_restarted(rig):
    assert rig.provision().ok
    s = rig.spec()
    assert wait_for(lambda: all(up(rig, s).values()))
    gone, kept = s.members[1], s.members[0]
    run(rig, "member_stop", "M1", gone.agent_id)
    assert rig.hub.finished[-1] == ("M1", "succeeded", "running", "")  # the team's status stays
    assert rig.reg.status(rig.slug) == "running"
    left = rig.launcher.stragglers(s, [gone])
    assert left == [], (gone.session_id, [c for _, c in left])  # by process, not by the tmux answer
    assert rig.launcher.member_alive(s, kept)
    assert not rig.launcher.member_alive(s, gone)
    for _ in range(3):  # a crash check is NOT a restart of a member the owner stopped
        rig.now += 60
        rig.sup.tick()
    assert not rig.launcher.member_alive(s, gone)
    assert not any(e == "member_restart" and k["member"] == gone.agent_id for e, k in rig.events)


@needs_tmux
def test_resume_brings_the_same_member_back_with_its_session(rig):
    assert rig.provision().ok
    s = rig.spec()
    assert wait_for(lambda: all(up(rig, s).values()))
    m = s.members[1]
    sid = m.session_id
    run(rig, "member_stop", "M2", m.agent_id)
    run(rig, "member_resume", "M3", m.agent_id)
    assert rig.hub.finished[-1] == ("M3", "succeeded", "running", "")
    assert wait_for(lambda: rig.launcher.member_alive(s, m))
    assert next(x for x in rig.spec().members if x.agent_id == m.agent_id).session_id == sid


@needs_tmux
def test_a_member_that_will_not_close_fails_loudly_and_is_not_marked_stopped(rig, monkeypatch):
    assert rig.provision().ok
    s = rig.spec()
    assert wait_for(lambda: all(up(rig, s).values()))
    m = s.members[1]
    straggler = subprocess.Popen(
        [
            "bash",
            "-c",
            "trap '' HUP TERM; while :; do sleep 1; done",
            "stuck",
            "--resume",
            m.session_id,
        ]
    )
    monkeypatch.setattr(launcher, "STOP_GRACE_S", 0.4)
    monkeypatch.setattr(rig.launcher, "kill", lambda pid, sig: None)
    try:
        assert wait_for(lambda: any(p == straggler.pid for p, _ in rig.launcher.stragglers(s, [m])))
        run(rig, "member_stop", "M4", m.agent_id)
        rid, state, team_status, said = rig.hub.finished[-1]
        assert (rid, state, team_status) == ("M4", "failed", "running")
        assert str(straggler.pid) in said and "still running" in said
        assert m.agent_id not in rig.reg.memory(rig.slug).get("stopped_members", [])
    finally:
        straggler.kill()
        straggler.wait(timeout=5)
