"""The engine end to end on REAL tmux sessions with a fake claude: provisioning into a scratch dir, idempotent retry, crash restart with
backoff, compaction at the threshold (checkpoint -> compact, staggered), usage pause/resume, runs issued by the hub."""

import itertools
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from hub_teams import launcher, policies, supervisor
from hub_teams.provision import Provisioner
from hub_teams.registry import Registry
from hub_teams.secrets import FakeStore
from hub_teams.supervisor import CHECKPOINT, TeamSupervisor
from hub_teams.tmuxio import Tmux
from tests.hub_teams.conftest import on_server
from tests.hub_teams.fakes import FakeHub, hub_payload

HERE = Path(__file__).parent
needs_tmux = pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not installed")
_n = itertools.count(1)


def quick_looks(seconds: float) -> None:
    """The fake claude is up at once: only the pause between the launcher's two looks for its prompt (`dialogs.settle`, 1.5 s
    for the real one) is shorter here. It still has to be seen twice in a row; every other pause is as long as asked."""
    time.sleep(0.3 if seconds == 1.5 else seconds)


class Rig:
    def __init__(self, tmp_path: Path):
        self.tmp = tmp_path
        self.slug = f"tt{os.getpid()}-{next(_n)}"
        self.home = tmp_path / "proj"
        self.projects = tmp_path / "projects"
        self.projects.mkdir()
        self.hub, self.store, self.tmux = FakeHub(), FakeStore(), Tmux()
        wrapper = tmp_path / "fakeclaude.sh"
        wrapper.write_text(
            f'#!/bin/bash\nexec env FAKE_PROJECTS={self.projects} FAKE_OWNER={os.getpid()} {sys.executable} {HERE / "fake_claude.py"} "$@"\n'
        )
        wrapper.chmod(0o755)
        self.launcher = launcher.TeamLauncher(
            self.tmux,
            "http://127.0.0.1:8700",
            Path(__file__).resolve().parents[2],
            str(wrapper),
            settle_timeout=40,
            token_cmd="echo faketoken",
            sleep=quick_looks,
        )
        self.reg = Registry(tmp_path / "state", roots=(tmp_path,))
        self.prov = Provisioner(
            self.hub,
            self.store,
            self.launcher,
            self.reg,
            "http://127.0.0.1:8700",
            roots=(tmp_path,),
        )
        self.now = time.time()
        self.events: list[tuple[str, dict]] = []
        self.usage = tmp_path / "usage.json"
        self.sup = TeamSupervisor(
            "mini",
            self.hub,
            self.reg,
            self.launcher,
            self.prov,
            self.tmux,
            self.usage,
            self.projects,
            (tmp_path,),
            clock=lambda: self.now,
            log=lambda e, k: self.events.append((e, k)),
        )
        self.lead, self.eng = f"{self.slug}-lead-1", f"{self.slug}-engineer-1"

    def payload(self, run_id="RUN1", **kw):
        return hub_payload(self.slug, str(self.home), run_id, **kw)

    def provision(self, run_id="RUN1", **kw):
        self.hub.payloads[run_id] = self.payload(run_id, **kw)
        out = self.prov.create(run_id, self.hub.payloads[run_id])
        if any("first turn was started" in d for r, _, _, d in self.hub.steps if r == run_id):
            # TEAM-WAKE-FROM-START: the kickoff ring lands in the lead's real pane; taken out of the log so that what a test
            # reads afterwards is what the supervisor typed
            assert wait_for(lambda: supervisor.DOORBELL_TEXT in self.messages(self.lead))
            self.team_file(f"messages-{self.lead}.log").unlink()
        return out

    def spec(self):
        loaded = self.reg.load(self.slug)
        assert loaded
        return loaded[0]

    def team_file(self, name):
        return self.home / ".agent-team" / name

    def messages(self, agent):
        p = self.team_file(f"messages-{agent}.log")
        return p.read_text().splitlines() if p.exists() else []

    def set_ctx(self, agent, pct):
        sid = self.spec().member(agent).session_id
        d = self.projects / "p"
        d.mkdir(exist_ok=True)
        tokens = int(pct * 10_000)  # the 5.x models run with a 1M window (TASK-175)
        (d / f"{sid}.jsonl").write_text(
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "model": "claude-sonnet-5-5",
                        "usage": {
                            "input_tokens": 1,
                            "cache_creation_input_tokens": 0,
                            "cache_read_input_tokens": tokens,
                        },
                    },
                }
            )
            + "\n"
        )

    def busy(self, agent, on=True):
        p = self.team_file(f"BUSY-{agent}")
        p.write_text("1") if on else p.unlink(missing_ok=True)

    def stop(self):
        self.tmux.kill_session(f"team-{self.slug}")


@pytest.fixture
def rig(tmp_path, own_server):
    r = Rig(tmp_path)
    yield r
    r.stop()


@needs_tmux
def test_a_command_for_a_server_that_is_gone_reaches_no_other(tmp_path):
    """Asked with a command that only reads: the real teams run on the shared server, and `kill-server` is sent the same way."""
    asked = subprocess.run(on_server(str(tmp_path / "gone"), "list-sessions"), capture_output=True)
    assert asked.returncode != 0 and asked.stdout == b""


@needs_tmux
def test_a_rigs_sessions_are_never_on_the_shared_server(rig):
    assert rig.tmux.new_session(f"team-{rig.slug}", "lead", str(rig.tmp), "sleep 60")
    shared = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_TMPDIR")}
    ls = ["tmux", "list-sessions", "-F", "#{session_name}"]
    there = subprocess.run(ls, capture_output=True, text=True, env=shared).stdout.split()
    here = subprocess.run(ls, capture_output=True, text=True).stdout.split()
    assert here == [f"team-{rig.slug}"] and here[0] not in there


@needs_tmux
def test_a_session_id_given_to_one_start_is_not_handed_on(rig):
    """It says which conversation THIS start resumes. Left in the environment, every member started from that session resumed it too."""
    assert rig.provision().ok
    s = rig.spec()
    shows = rig.tmp / "shows.sh"
    shows.write_text('#!/bin/bash\necho "args $*"\necho "left ${TEAM_SESSION_ID:-none} ${TEAM_NEW_SESSION:-none}"\n')  # fmt: skip
    shows.chmod(0o755)
    text = launcher.render_launch_sh(s, s.lead, "http://127.0.0.1:8700", str(shows), "echo t")
    given = "11111111-1111-1111-1111-111111111111"
    env = {**os.environ, "TEAM_SESSION_ID": given, "TEAM_NEW_SESSION": "1"}
    out = subprocess.run(["bash", "-c", text], capture_output=True, text=True, env=env).stdout
    assert f"--session-id {given}" in out and "left none none" in out


def wait_for(cond, timeout=25.0, step=0.3):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(step)
    return False


# ---------------------------------------------------------------- provisioning
@needs_tmux
def test_provision_end_to_end_into_a_scratch_dir(rig):
    out = rig.provision()
    assert out.ok, (out.failed_step, out.detail)
    # every step reported, in order, running then ok
    seq = [(s, st) for (_, s, st, _) in rig.hub.steps]
    expected = []
    for name in (
        "validate",
        "identities",
        "charter",
        "grounding",
        "launch",
        "kickoff",
        "supervisor",
    ):
        expected += [(name, "running"), (name, "ok")]
    assert seq == expected
    # identities: scopes by role, tokens only in the secret store
    assert (
        "hub:directives" in rig.hub.agents[rig.lead]
        and "hub:directives" not in rig.hub.agents[rig.eng]
        and not any(
            {"hub:teams", "hub:provision", "admin"} & set(v) for v in rig.hub.agents.values()
        )  # cross-team, provisioning and admin powers are never given to members
    )
    assert (
        rig.store.get(rig.lead) == f"tok-{rig.lead}" and rig.store.get(rig.eng) == f"tok-{rig.eng}"
    )
    assert ("room_sync", rig.slug) in rig.hub.calls
    # charter + grounding on disk, and no token anywhere in the team dir
    for f in (
        "TEAM.md",
        f"ROLE-{rig.lead}.md",
        f"RESUME_PLAN-{rig.eng}.md",
        "bin/forbidden-ops-gate.sh",
        f"members/{rig.eng}/launch.sh",
        "kickoff.json",
    ):
        assert rig.team_file(f).exists(), f
    for p in (rig.home / ".agent-team").rglob("*"):
        if p.is_file():
            assert "tok-" not in p.read_text(errors="ignore"), p
    assert "@.agent-team/TEAM.md" in (rig.home / "CLAUDE.md").read_text()
    # tmux: one session, a window per member, both claude processes up with fixed session ids
    t = rig.tmux
    assert t.has_session(f"team-{rig.slug}") and sorted(t.windows(f"team-{rig.slug}")) == [
        "engineer-1",
        "lead-0",
    ]
    assert wait_for(
        lambda: (
            rig.team_file(f"starts-{rig.lead}.log").exists()
            and rig.team_file(f"starts-{rig.eng}.log").exists()
        )
    )
    sh = rig.team_file(f"members/{rig.eng}/launch.sh").read_text()
    assert (
        "--model haiku" in sh
        and "--effort low" in sh
        and rig.spec().member(rig.eng).session_id in sh
    )
    # kickoff to the lead, once; registry knows the team
    assert [(to, d.get("kind")) for to, _, d in rig.hub.dms] == [(rig.lead, "team_kickoff")]
    assert "build the pipeline" in rig.hub.dms[0][1] and "Ship v1" in rig.hub.dms[0][1]
    assert rig.reg.status(rig.slug) == "running"
    assert ("tmux", rig.eng, f"team-{rig.slug}:engineer-1") in rig.hub.calls


@needs_tmux
def test_retry_after_a_failed_step_is_idempotent(rig):
    rig.hub.fail["send_dm"] = 1
    out = rig.provision()
    assert not out.ok and out.failed_step == "kickoff"
    assert ("kickoff", "failed") in [(s, st) for (_, s, st, _) in rig.hub.steps]
    assert (
        json.loads(rig.team_file("kickoff.json").read_text())["state"] == "pending"
        and rig.hub.dms == []
    )
    first_sids = (
        {m: rig.team_file(f"starts-{m}.log").read_text() for m in (rig.lead, rig.eng)}
        if wait_for(lambda: rig.team_file(f"starts-{rig.eng}.log").exists())
        else {}
    )
    rig.hub.steps.clear()
    out2 = rig.provision("RUN2")
    assert out2.ok
    assert (
        len([c for c in rig.hub.calls if c[0] == "create_agent"]) == 2
    )  # no identity created twice
    assert not any(c[0] == "rotate" for c in rig.hub.calls)
    launch_detail = next(d for (_, s, st, d) in rig.hub.steps if s == "launch" and st == "ok")
    assert (
        "started 0" in launch_detail and "already up 2" in launch_detail
    )  # running members left alone
    assert len(rig.hub.dms) == 1  # the kickoff is sent exactly once
    for m, text in first_sids.items():
        assert rig.team_file(f"starts-{m}.log").read_text() == text  # no second claude start


@needs_tmux
def test_identity_failure_stops_the_run_and_a_retry_converges(rig):
    rig.hub.fail["room_sync"] = 1
    out = rig.provision()
    assert not out.ok and out.failed_step == "identities" and "boom" in out.detail
    assert not rig.tmux.has_session(f"team-{rig.slug}")  # nothing launched after a failed step
    assert rig.provision("RUN2").ok
    assert (
        len([c for c in rig.hub.calls if c[0] == "create_agent"]) == 2
    )  # tokens were kept from the failed attempt


@needs_tmux
def test_existing_hub_agent_without_a_local_token_gets_a_rotated_one(rig):
    rig.hub.existing.add(rig.lead)
    assert rig.provision().ok
    assert ("rotate", rig.lead) in rig.hub.calls and rig.store.get(rig.lead) == f"tok2-{rig.lead}"


def test_validation_failure_is_a_failed_validate_step(rig):
    bad = rig.payload()
    bad["home_dir"] = "/etc/nope"
    bad["team"]["home_dir"] = "/etc/nope"
    out = rig.prov.create("RUNX", bad)
    assert not out.ok and out.failed_step == "validate" and "home_dir" in out.detail
    assert [(s, st) for (_, s, st, _) in rig.hub.steps][-1] == ("validate", "failed")
    assert rig.hub.agents == {}  # nothing was created


# ---------------------------------------------------------------- supervisor: crash restart with backoff
@needs_tmux
def test_killed_member_is_restarted_with_backoff(rig):
    assert rig.provision().ok
    s = rig.spec()
    lead = s.lead
    assert wait_for(lambda: rig.launcher.member_alive(s, lead))
    rig.tmux.kill_window(s.tmux_session, lead.window)
    assert not rig.launcher.member_alive(s, lead)
    rig.sup.tick()
    assert wait_for(lambda: rig.launcher.member_alive(s, lead)), rig.events
    assert any(e == "member_restart" and k["member"] == rig.lead for e, k in rig.events)
    # crash again at the same instant: backoff (5 s) holds the restart back; later it goes through
    rig.tmux.kill_window(s.tmux_session, lead.window)
    rig.sup.tick()
    assert not rig.launcher.member_alive(s, lead)
    rig.now += 6
    rig.sup.tick()
    assert wait_for(lambda: rig.launcher.member_alive(s, lead))
    assert sum(1 for e, k in rig.events if e == "member_restart" and k["member"] == rig.lead) == 2
    # the restart resumes the same session (a transcript now exists once the member has run)
    assert rig.team_file(f"starts-{rig.lead}.log").read_text().split().count("new") >= 1


@needs_tmux
def test_a_claude_that_exited_leaving_a_shell_is_restarted(rig):
    assert rig.provision().ok
    s = rig.spec()
    m = s.member(rig.eng)
    rig.tmux.type(s.tmux_session, m.window, "quit")  # fake claude exits; the window closes with it
    assert wait_for(lambda: not rig.launcher.member_alive(s, m))
    rig.now += 1000
    rig.sup.tick()
    assert wait_for(lambda: rig.launcher.member_alive(s, m))


# ---------------------------------------------------------------- compaction policy
@needs_tmux
def test_compaction_triggers_at_threshold_checkpoint_then_compact_staggered(rig):
    assert rig.provision().ok
    assert any(
        "first turn was started" in d for *_, d in rig.hub.steps
    )  # the lead's first turn needs nobody
    s = rig.spec()
    assert wait_for(lambda: all(rig.launcher.member_alive(s, m) for m in s.members))
    rig.now = time.time()
    rig.set_ctx(rig.lead, 54)
    rig.set_ctx(rig.eng, 60)
    rig.sup.tick()  # lead below 55%: nothing; the engineer is over: checkpoint requested
    assert wait_for(lambda: any(m.startswith("Checkpoint:") for m in rig.messages(rig.eng)))
    assert rig.messages(rig.lead) == []
    rig.set_ctx(
        rig.lead, 70
    )  # the lead crosses the threshold while the engineer is mid-compaction: stagger
    rig.sup.tick()
    assert [m for m in rig.messages(rig.lead) if m.startswith("Checkpoint:")] == []
    # the engineer wrote RESUME_PLAN and is idle: the supervisor now sends /compact with a focus line
    assert wait_for(
        lambda: (
            (
                rig.team_file(f"RESUME_PLAN-{rig.eng}.md").stat().st_mtime
                if rig.team_file(f"RESUME_PLAN-{rig.eng}.md").exists()
                else 0
            )
            > rig.now - 5
        )
    )
    rig.now = time.time()
    rig.sup.tick()
    assert wait_for(lambda: any(m.startswith("/compact keep:") for m in rig.messages(rig.eng)))
    assert wait_for(lambda: rig.team_file(f"ops-{rig.eng}.log").exists())
    rig.now = time.time() + 1
    rig.sup.tick()  # context dropped (fake claude shrank the transcript): the op completes
    assert any(
        e == "compaction_done" and k["member"] == rig.eng and k["confirmed"] for e, k in rig.events
    )
    assert rig.reg.memory(rig.slug)["last_compaction"][rig.eng] > 0
    rig.now = time.time() + 2
    rig.sup.tick()  # only now the lead's turn
    assert wait_for(lambda: any(m.startswith("Checkpoint:") for m in rig.messages(rig.lead)))


@needs_tmux
def test_compaction_waits_for_the_step_to_finish_and_rotate_mode_clears(rig):
    assert rig.provision(policies={"compaction_mode": "rotate"}).ok
    s = rig.spec()
    assert wait_for(lambda: all(rig.launcher.member_alive(s, m) for m in s.members))
    rig.now = time.time()
    rig.set_ctx(rig.eng, 65)
    rig.busy(rig.eng)
    assert wait_for(
        lambda: policies.pane_busy(rig.tmux.pane(s.tmux_session, s.member(rig.eng).window))
    )
    rig.sup.tick()
    assert rig.messages(rig.eng) == []  # mid-step: nothing typed
    rig.busy(rig.eng, False)
    assert wait_for(
        lambda: not policies.pane_busy(rig.tmux.pane(s.tmux_session, s.member(rig.eng).window))
    )
    rig.sup.tick()
    assert wait_for(lambda: any(m.startswith("Checkpoint:") for m in rig.messages(rig.eng)))
    rig.now = time.time()
    rig.sup.tick()
    assert wait_for(
        lambda: "/clear" in rig.messages(rig.eng)
    )  # rotate = checkpoint, /clear (SessionStart reloads the charter)
    assert not any(m.startswith("/compact") for m in rig.messages(rig.eng))


@needs_tmux
def test_compaction_off_never_types(rig):
    assert rig.provision(
        policies={"compaction_lead": {"mode": "off"}, "compaction_members": {"mode": "off"}}
    ).ok
    s = rig.spec()
    assert wait_for(lambda: all(rig.launcher.member_alive(s, m) for m in s.members))
    rig.set_ctx(rig.eng, 95)
    rig.set_ctx(rig.lead, 95)
    rig.sup.tick()
    time.sleep(1)
    assert rig.messages(rig.eng) == [] and rig.messages(rig.lead) == []


# ---------------------------------------------------------------- usage policy
@needs_tmux
def test_usage_pause_at_threshold_and_resume_after_reset(rig):
    assert rig.provision().ok
    s = rig.spec()
    assert wait_for(lambda: all(rig.launcher.member_alive(s, m) for m in s.members))
    rig.now = time.time()
    rig.usage.write_text(
        json.dumps(
            {
                "captured_at": rig.now,
                "rate_limits": {"five_hour": {"used_percentage": 96, "resets_at": rig.now + 120}},
            }
        )
    )
    rig.busy(rig.eng)
    assert wait_for(
        lambda: policies.pane_busy(rig.tmux.pane(s.tmux_session, s.member(rig.eng).window))
    )
    rig.sup.tick()
    assert (rig.home / ".agent-team" / "PAUSE").exists() and rig.reg.status(rig.slug) == "paused"
    assert wait_for(
        lambda: any(m.startswith("Usage pause:") for m in rig.messages(rig.eng))
    )  # the busy member is told to checkpoint
    assert not any(
        m.startswith("Usage pause:") for m in rig.messages(rig.lead)
    )  # an idle one is left alone
    pause = json.loads((rig.home / ".agent-team" / "PAUSE").read_text())
    assert pause["resume_at"] == rig.now + 180  # reset + 60 s
    assert rig.hub.states[-1][2][0]["state"] == "paused"
    note = rig.hub.pauses[-1][1]  # TASK-196: the hub is told why and until when
    assert note and "95%" in note["reason"] and note["resume_at"] == pause["resume_at"]
    # the pause gate really denies work while PAUSE exists
    gate = rig.home / ".agent-team" / "bin" / "pause-gate.sh"
    import subprocess

    env = {**os.environ, "OVERNIGHT_PAUSE_FILE": str(rig.home / ".agent-team" / "PAUSE")}
    deny = subprocess.run(
        ["bash", str(gate)],
        input=json.dumps({"tool_input": {"command": "echo hi"}}),
        capture_output=True,
        text=True,
        env=env,
    )
    assert "deny" in deny.stdout
    # before the reset: still paused. After reset + 60 s with a low reading: resumed
    rig.now += 100
    rig.usage.write_text(
        json.dumps(
            {
                "captured_at": rig.now,
                "rate_limits": {"five_hour": {"used_percentage": 99, "resets_at": rig.now + 20}},
            }
        )
    )
    rig.sup.tick()
    assert rig.reg.status(rig.slug) == "paused"
    rig.now += 100
    rig.usage.write_text(
        json.dumps(
            {
                "captured_at": rig.now,
                "rate_limits": {"five_hour": {"used_percentage": 3, "resets_at": rig.now + 18000}},
            }
        )
    )
    rig.busy(rig.eng, False)
    rig.sup.tick()
    assert (
        rig.reg.status(rig.slug) == "running" and not (rig.home / ".agent-team" / "PAUSE").exists()
    )
    rig.now += 31
    rig.sup.tick()
    assert rig.hub.pauses[-1][1] is None  # running again: the hub's pause note is cleared
    assert wait_for(
        lambda: (
            any(m.startswith("Resume:") for m in rig.messages(rig.lead))
            and any(m.startswith("Resume:") for m in rig.messages(rig.eng))
        )
    )


# ---------------------------------------------------------------- runs issued by the hub (start / stop / pause / resume / edit)
@needs_tmux
def test_stop_pause_resume_start_runs_from_the_hub(rig):
    assert rig.provision().ok
    s = rig.spec()
    assert wait_for(lambda: all(rig.launcher.member_alive(s, m) for m in s.members))

    def run(action, rid):
        rig.hub.payloads[rid] = rig.payload(rid, action=action)
        rig.hub.requested.append({"id": rid, "action": action})
        rig.sup.tick()

    run("pause", "P1")
    assert (
        rig.hub.finished[-1] == ("P1", "succeeded", "paused", "")
        and rig.reg.status(rig.slug) == "paused"
    )
    rig.now += 10**6  # a manual pause never auto-resumes, however long
    rig.sup.tick()
    assert rig.reg.status(rig.slug) == "paused"
    run("resume", "R1")
    assert (
        rig.hub.finished[-1] == ("R1", "succeeded", "running", "")
        and rig.reg.status(rig.slug) == "running"
    )
    run("stop", "S1")
    assert rig.hub.finished[-1] == ("S1", "succeeded", "stopped", "") and not rig.tmux.has_session(
        s.tmux_session
    )
    assert rig.reg.status(rig.slug) == "stopped"
    run("start", "T1")
    assert rig.hub.finished[-1] == ("T1", "succeeded", "running", "")
    assert wait_for(lambda: all(rig.launcher.member_alive(s, m) for m in s.members))
    assert (
        "S1" in rig.hub.claimed and rig.hub.list_requested_runs("mini") == []
    )  # claimed runs are not taken twice


@needs_tmux
def test_edit_adds_a_member_regenerates_charter_and_restarts_on_model_change(rig):
    assert rig.provision().ok
    s = rig.spec()
    assert wait_for(lambda: all(rig.launcher.member_alive(s, m) for m in s.members))
    eng2 = f"{rig.slug}-engineer-2"
    members = [
        {
            "agent_id": rig.lead,
            "role_title": "Team lead",
            "role_key": "lead",
            "parent_agent_id": None,
            "model": "sonnet",
            "position": 0,
        },
        {
            "agent_id": rig.eng,
            "role_title": "Engineer",
            "role_key": "engineer",
            "parent_agent_id": rig.lead,
            "model": "sonnet",
            "effort": "low",
            "position": 1,
        },  # haiku -> sonnet
        {
            "agent_id": eng2,
            "role_title": "Second engineer",
            "role_key": "engineer",
            "parent_agent_id": rig.lead,
            "model": "haiku",
            "position": 2,
        },
    ]
    rig.hub.payloads["E1"] = rig.payload("E1", members=members, action="edit")
    rig.hub.requested.append({"id": "E1", "action": "edit"})
    rig.sup.tick()
    assert rig.hub.finished[-1][:2] == ("E1", "succeeded"), rig.hub.finished
    assert eng2 in rig.hub.agents and rig.team_file(f"ROLE-{eng2}.md").exists()
    assert eng2 in rig.team_file("TEAM.md").read_text()
    assert wait_for(
        lambda: (
            eng2 in str(rig.tmux.windows(s.tmux_session))
            or "engineer-2" in rig.tmux.windows(s.tmux_session)
        )
    )
    assert any(
        to == rig.lead and d.get("kind") == "team_charter_updated" for to, _, d in rig.hub.dms
    )
    # the engineer is idle, so the same tick that applied the edit restarted it on the new model (a busy one would wait: restart_at_idle)
    assert wait_for(lambda: len(rig.team_file(f"starts-{rig.eng}.log").read_text().split()) >= 2)
    assert rig.reg.memory(rig.slug).get("restart_at_idle", []) == []
    assert "--model sonnet" in rig.team_file(f"members/{rig.eng}/launch.sh").read_text()


@needs_tmux
def test_another_account_closes_what_a_failed_team_left_open(rig, monkeypatch):
    """TEAM-ACCOUNT: the next Start would call an open window "already up" and leave it on the old account."""
    monkeypatch.setenv("HOME", str(rig.tmp))
    assert rig.provision().ok
    s = rig.spec()
    assert wait_for(lambda: all(rig.launcher.member_alive(s, m) for m in s.members))
    rig.hub.payloads["E1"] = rig.payload(
        "E1", policies={"claude_account": "claude-b"}, action="edit"
    )
    rig.hub.requested.append({"id": "E1", "action": "edit"})
    rig.reg.set_status(rig.slug, "failed")
    rig.sup.tick()
    assert rig.hub.finished[-1][:2] == ("E1", "succeeded"), rig.hub.finished
    assert not rig.tmux.has_session(s.tmux_session)
    assert rig.spec().policies.claude_account == "claude-b"
    assert ".claude-b" in rig.team_file(f"members/{rig.lead}/launch.sh").read_text()


@needs_tmux
def test_hard_stop_ends_the_team(rig):
    assert rig.provision(policies={"hard_stop": "2000-01-01T00:00"}).ok
    s = rig.spec()
    rig.sup.tick()
    assert rig.reg.status(rig.slug) == "stopped" and not rig.tmux.has_session(s.tmux_session)


def test_bad_run_never_kills_the_supervisor(rig):
    rig.hub.requested.append(
        {"id": "X1", "action": "create"}
    )  # no payload registered: get_spec raises
    rig.sup.tick()
    assert rig.hub.finished[-1][:2] == ("X1", "failed")
    assert any(e == "run_error" for e, _ in rig.events)


def test_member_state_reports_every_30_seconds(rig):
    rig.reg.save(
        __import__("hub_teams.spec", fromlist=["x"]).parse_spec(
            __import__("hub_teams.spec", fromlist=["x"]).spec_dict_from_hub(rig.payload()),
            (rig.tmp,),
        ),
        "stopped",
    )
    rig.sup.tick()
    assert (
        len(rig.hub.states) == 1
        and rig.hub.states[0][0] == rig.slug
        and rig.hub.states[0][1] == "mini"
    )
    rig.now += 10
    rig.sup.tick()
    assert len(rig.hub.states) == 1
    rig.now += 25
    rig.sup.tick()
    assert len(rig.hub.states) == 2


def test_checkpoint_text_names_the_files():
    assert "RESUME_PLAN-{agent}.md" in CHECKPOINT and "LANE" in CHECKPOINT
