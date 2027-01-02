"""TASK-173: an ADOPTED team (it already runs in tmux): provisioning creates identities only for members without one, writes the charter
without touching the repo's CLAUDE.md, never launches/kills/types into the windows; the supervisor only observes (no restarts, compaction,
usage pause); start/stop/archive runs are refused or harmless. A recording fake tmux proves no mutating call is ever made."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from hub_teams import identity, launcher
from hub_teams.provision import Provisioner
from hub_teams.registry import Registry
from hub_teams.secrets import FakeStore
from hub_teams.spec import SpecError, parse_spec, spec_dict_from_hub, spec_to_dict
from hub_teams.supervisor import TeamSupervisor
from tests.hub_teams.fakes import FakeHub

LEAD, E1, E2 = "lead", "agent-hub-eng1", "agent-hub-eng2"
STATUS = "  me ~/dev/agent-infra | Sonnet 5.5 | ctx 41% | 5h 38%\n"


class RecTmux:
    """A tmux that only answers questions and RECORDS every mutating call (there must be none)."""

    def __init__(self) -> None:
        self.session = "agent-infra"
        self.win = {
            "lead": "❯ \n" + STATUS,
            "eng1": "✢ Reading… (2m · esc to interrupt)\n" + STATUS.replace("41", "73"),
            "eng2": "❯ \n" + STATUS.replace("41", "12"),
        }
        self.mutations: list[tuple[Any, ...]] = []

    def has_session(self, s: str) -> bool:
        return s == self.session

    def windows(self, s: str) -> list[str]:
        return list(self.win) if s == self.session else []

    def pane(self, s: str, w: str, lines: int = 60) -> str:
        return self.win.get(w, "")

    def pane_command(self, s: str, w: str) -> str:
        return "claude"

    def type(self, *a: Any, **_: Any) -> None:
        self.mutations.append(("type", *a))

    def key(self, *a: Any) -> None:
        self.mutations.append(("key", *a))

    def new_window(self, *a: Any) -> bool:
        self.mutations.append(("new_window", *a))
        return True

    def new_session(self, *a: Any) -> bool:
        self.mutations.append(("new_session", *a))
        return True

    def kill_window(self, *a: Any) -> None:
        self.mutations.append(("kill_window", *a))

    def kill_session(self, *a: Any) -> None:
        self.mutations.append(("kill_session", *a))


def payload(home: Path, run_id: str = "RUN1", action: str = "create") -> dict[str, Any]:
    def m(aid, title, role, parent, model, pos, window, ready):
        return {"agent_id": aid, "role_title": title, "role_key": role, "parent_agent_id": parent, "model": model, "effort": "high",
                "position": pos, "tmux_target": f"agent-infra:{window}", "session_id": None, "agent_ready": ready}  # fmt: skip

    ms = [
        m(LEAD, "Team lead", "lead", None, "opus", 0, "lead", True),
        m(E1, "Engineer 1 (Agent Hub)", "engineer", LEAD, "sonnet", 1, "eng1", False),
        m(E2, "Engineer 2 (Agent Hub)", "engineer", LEAD, "sonnet", 2, "eng2", False),
    ]
    team = {"id": "agent-hub", "name": "Agent Hub", "purpose": "build", "focus": "build", "kind": "claude_code", "host": "mini",
            "home_dir": str(home), "mode": "adopted", "tmux_session": "agent-infra", "policies": {}, "members": ms}  # fmt: skip
    return {
        "run": {"id": run_id, "action": action, "state": "running"},
        "team": team,
        "members": ms,
        "host": "mini",
        "home_dir": str(home),
        "policies": {},
    }


class Rig:
    def __init__(self, tmp: Path) -> None:
        self.home = tmp / "repo"
        self.home.mkdir()
        (self.home / "CLAUDE.md").write_text("# the repo's checked-in rules\n")
        self.hub, self.store, self.tmux = FakeHub(), FakeStore(), RecTmux()
        self.launcher = launcher.TeamLauncher(
            self.tmux,  # type: ignore[arg-type]
            "http://127.0.0.1:8700",
            Path(__file__).resolve().parents[2],
            "claude",
            token_cmd="echo t",
        )  # type: ignore[arg-type]
        self.reg = Registry(tmp / "state", roots=(tmp,))
        self.prov = Provisioner(
            self.hub, self.store, self.launcher, self.reg, "http://127.0.0.1:8700", roots=(tmp,)
        )
        self.now = 1_000_000.0
        self.sup = TeamSupervisor(
            "mini",
            self.hub,
            self.reg,
            self.launcher,
            self.prov,
            self.tmux,  # type: ignore[arg-type]
            tmp / "usage.json",
            tmp / "projects",
            (tmp,),
            clock=lambda: self.now,
        )  # type: ignore[arg-type]
        self.hub.existing.add(LEAD)  # the lead already has a hub identity

    def run(self, action="create", run_id="RUN1"):
        p = payload(self.home, run_id, action)
        self.hub.payloads[run_id] = p
        return self.prov.create(run_id, p)


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


def test_spec_parses_adopted_windows_session_and_existing_flags_and_round_trips(tmp_path):
    d = spec_dict_from_hub(payload(tmp_path))
    d["run_id"] = "R"
    s = parse_spec(d, (tmp_path.parent,))
    assert (
        s.adopted
        and s.tmux_session == "agent-infra"
        and [m.window for m in s.members] == ["lead", "eng1", "eng2"]
    )
    assert [m.existing for m in s.members] == [True, False, False]
    assert parse_spec(spec_to_dict(s), (tmp_path.parent,)) == s
    for bad in ({"tmux_session": ""}, {"mode": "weird"}):
        with pytest.raises(SpecError):
            parse_spec({**d, **bad}, (tmp_path.parent,))
    nowin = json.loads(json.dumps(d))
    nowin["members"][1]["window"] = ""
    with pytest.raises(SpecError):
        parse_spec(nowin, (tmp_path.parent,))


def test_provisioning_creates_only_missing_identities_reuses_the_lead_and_never_touches_windows_or_claude_md(
    rig,
):
    out = rig.run()
    assert out.ok, out
    assert [c for c in rig.hub.calls if c[0] == "create_agent"] == [
        ("create_agent", E1),
        ("create_agent", E2),
    ]
    assert not [
        c for c in rig.hub.calls if c[0] in ("rotate", "revoke")
    ]  # the lead is never rotated or revoked
    assert rig.store.get(E1) and rig.store.get(E2) and not rig.store.get(LEAD)
    assert rig.hub.agents[E1] == ["hub:read", "hub:send", "hub:tasks"]  # the normal worker scopes
    assert rig.tmux.mutations == []  # no launch, no kill, no typing
    assert (
        rig.home / "CLAUDE.md"
    ).read_text() == "# the repo's checked-in rules\n"  # no managed block
    adopted = (rig.home / ".agent-team" / "ADOPTED.md").read_text()
    assert "agent-infra:eng1" in adopted and "TEAM_SESSION_ID" in adopted and "launch.sh" in adopted
    for f in ("TEAM.md", "hierarchy.json", f"ROLE-{E1}.md"):
        assert (rig.home / ".agent-team" / f).exists()
    assert (
        rig.home / ".agent-team" / "members" / E1 / "mcp.json"
    ).exists()  # per-member hub_channel config for the later restart
    launch = (rig.home / ".agent-team" / "members" / E1 / "launch.sh").read_text()
    assert (
        "TEAM_SESSION_ID" in launch
        and "hub_channel" in (rig.home / ".agent-team" / "members" / E1 / "mcp.json").read_text()
    )
    assert (
        "tmux",
        E1,
        "agent-infra:eng1",
    ) in rig.hub.calls and rig.hub.dms == []  # windows recorded, no kickoff DM
    steps = {s[1]: s[3] for s in rig.hub.steps if s[2] == "ok"}
    assert "nothing was started" in steps["launch"] and steps["kickoff"].startswith("skipped")


def test_a_missing_window_or_session_fails_the_launch_step_without_starting_anything(rig):
    del rig.tmux.win["eng2"]
    out = rig.run()
    assert not out.ok and out.failed_step == "launch" and "eng2" in out.detail
    assert rig.tmux.mutations == []
    rig.tmux.session = "other"
    assert rig.run(run_id="RUN2").failed_step == "launch"
    assert rig.tmux.mutations == []


def test_retry_is_idempotent_existing_identities_are_kept(rig):
    assert rig.run().ok
    p = payload(rig.home, "RUN2")
    for m in p["members"]:
        m["agent_ready"] = True
    rig.hub.payloads["RUN2"] = p
    assert rig.prov.create("RUN2", p).ok
    assert len([c for c in rig.hub.calls if c[0] == "create_agent"]) == 2 and not [
        c for c in rig.hub.calls if c[0] == "rotate"
    ]
    assert rig.tmux.mutations == []


def test_supervisor_observes_only_reports_state_and_ctx_from_the_status_line_and_never_acts(rig):
    assert rig.run().ok
    rig.reg.set_status("agent-hub", "running")
    for _ in range(
        3
    ):  # a busy member at 73% would be compacted by a managed team; a window could even be "down"
        rig.now += 100
        rig.sup.tick()
    assert rig.tmux.mutations == []
    (team, host, members) = rig.hub.states[-1]
    got = {m["agent_id"]: (m["state"], m["ctx_pct"]) for m in members}
    assert got == {LEAD: ("idle", 41), E1: ("busy", 73), E2: ("idle", 12)}
    rig.hub.states.clear()
    rig.now += 100
    rig.sup.heartbeat()  # the heartbeat thread path reports the same facts, still read-only
    assert rig.hub.states and rig.tmux.mutations == []
    del rig.tmux.win["eng1"]  # a window that vanished is reported down, NOT restarted
    rig.now += 100
    rig.sup.tick()
    assert {m["agent_id"]: m["state"] for m in rig.hub.states[-1][2]}[
        E1
    ] == "down" and rig.tmux.mutations == []


def test_start_stop_pause_resume_runs_are_refused_and_archive_touches_nothing(rig):
    assert rig.run().ok
    for action in ("stop", "pause", "start", "resume"):
        rig.hub.payloads["R-" + action] = payload(rig.home, "R-" + action, action)
        rig.hub.requested.append({"id": "R-" + action, "action": action})
        rig.sup.handle_runs()
    states = {f[0]: f[1] for f in rig.hub.finished if f[0].startswith("R-")}
    assert states == {
        "R-stop": "failed",
        "R-pause": "failed",
        "R-start": "failed",
        "R-resume": "failed",
    }
    rig.hub.payloads["R-arch"] = payload(rig.home, "R-arch", "archive")
    rig.hub.requested.append({"id": "R-arch", "action": "archive"})
    rig.sup.handle_runs()
    assert ("R-arch", "succeeded", "archived", "") in rig.hub.finished
    assert (
        rig.tmux.mutations == []
        and not [c for c in rig.hub.calls if c[0] == "revoke"]
        and (rig.home / "CLAUDE.md").exists()
    )


def test_the_launcher_itself_refuses_an_adopted_team(rig):
    assert rig.run().ok
    spec = rig.reg.load("agent-hub")[0]
    for call in (
        lambda: rig.launcher.launch(spec),
        lambda: rig.launcher.stop(spec),
        lambda: rig.launcher.start_member(spec, spec.members[1]),
    ):
        with pytest.raises(launcher.AdoptedTeam):
            call()
    assert rig.tmux.mutations == []


def test_a_managed_spec_is_unchanged_by_the_new_fields(tmp_path):
    d = spec_dict_from_hub(
        {
            "run": {"id": "R"},
            "team": {
                "id": "tmx",
                "name": "T",
                "host": "mini",
                "home_dir": str(tmp_path / "dev" / "p"),
            },
            "members": [
                {
                    "agent_id": "tmx-lead-1",
                    "role_key": "lead",
                    "model": "opus",
                    "role_title": "Lead",
                }
            ],
        }
    )
    s = parse_spec(d, (tmp_path,))
    assert (
        not s.adopted
        and s.tmux_session == "team-tmx"
        and s.members[0].window == "lead-0"
        and s.members[0].existing is False
    )


def test_a_lead_running_claude_under_a_bash_wrapper_is_up_not_down(rig):
    """The build team's lead runs `claude` under lead-restart.sh: tmux's foreground command is `bash`, but its status line is there."""
    assert rig.run().ok
    rig.reg.set_status("agent-hub", "running")
    rig.tmux.pane_command = lambda s, w: "bash" if w == "lead" else "claude"  # type: ignore[method-assign]
    rig.now += 100
    rig.sup.tick()
    got = {m["agent_id"]: m["state"] for m in rig.hub.states[-1][2]}
    assert got[LEAD] == "idle"
    rig.tmux.win["lead"] = "$ \n"  # a bare shell with no Claude status line really is down
    rig.now += 100
    rig.sup.tick()
    assert {m["agent_id"]: m["state"] for m in rig.hub.states[-1][2]}[
        LEAD
    ] == "down" and rig.tmux.mutations == []


@pytest.mark.parametrize("forbidden", [False, True])
def test_an_adopted_member_gets_the_agent_tool_disallowed_only_when_the_team_says_so(
    tmp_path, forbidden
):
    d = spec_dict_from_hub(payload(tmp_path))
    d["run_id"] = "R"
    if forbidden:
        d["policies"]["no_subagents"] = True
    s = parse_spec(d, (tmp_path.parent,))
    for m in s.members:
        sh = launcher.render_launch_sh(s, m, "http://127.0.0.1:8700")
        assert ("--disallowedTools Agent Workflow \\\n  --mcp-config" in sh) is forbidden, sh
        assert ("--disallowedTools" in sh) is forbidden
        # its profile stays its own: the only settings file it is given is the one with the team's start text
        assert sh.count("--settings") == 1 and "settings-adopted.json" in sh
        assert "--setting-sources" not in sh and "--strict-mcp-config" not in sh


def test_an_adopted_member_takes_the_plugin_channel_only_when_the_managed_file_allows_it(tmp_path):
    """CHANNELS-FOR-TEAM: the generated script, run for real with a claude that only says what it was given."""
    d = spec_dict_from_hub(payload(tmp_path))
    d["run_id"] = "R"
    s = parse_spec(d, (tmp_path.parent,))
    m = s.members[0]
    fake = tmp_path / "claude"
    fake.write_text('#!/bin/sh\necho "push=${HUB_CHANNEL_PUSH:-} repo=${HUB_REPO:-} args=$*"\n')
    fake.chmod(0o755)
    sh = launcher.render_launch_sh(
        s, m, "http://127.0.0.1:8700", claude=str(fake), token_cmd="echo tok"
    )
    Path(s.home_dir).mkdir(parents=True, exist_ok=True)
    allowed = tmp_path / "managed.json"
    allowed.write_text(
        json.dumps(
            {
                "channelsEnabled": True,
                "allowedChannelPlugins": [{"marketplace": "agent-infra", "plugin": "agent-hub"}],
            }
        )
    )

    def run(managed: Path, **env: str) -> str:
        full = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "MANAGED_SETTINGS": str(managed)}
        got = subprocess.run(
            ["bash", "-c", sh], env={**full, **env}, capture_output=True, text=True, timeout=30
        )
        assert got.returncode == 0, got.stderr
        return got.stdout

    on = run(allowed)
    # not the string the member's own server is started with: Claude Code would drop the plugin's copy
    assert "push=1" in on and f"repo={launcher.repo_root()}/. " in on
    assert "--channels plugin:agent-hub@agent-infra" in on and "--mcp-config" in on
    for off in (run(tmp_path / "none.json"), run(allowed, TEAM_PLUGIN_CHANNEL="0")):
        assert "--channels" not in off and "push= " in off and "--mcp-config" in off
    assert "--channels" not in launcher.render_launch_sh(
        s, m, "http://127.0.0.1:8700", dev_channel=True
    )


@pytest.mark.parametrize("setting", [None, True, False])
def test_the_agent_hub_lead_and_opted_in_members_start_with_remote_control(tmp_path, setting):
    """LEAD-REMOTE-CONTROL: the generated script, run for real with a claude that only prints its arguments, one per line."""
    raw = payload(tmp_path)
    assert raw["team"]["id"] == "agent-hub"
    for x in raw["members"]:
        x["remote_control"] = setting
    d = spec_dict_from_hub(raw)
    d["run_id"] = "R"
    s = parse_spec(d, (tmp_path.parent,))
    assert parse_spec(spec_to_dict(s), (tmp_path.parent,)).members == s.members
    fake = tmp_path / "claude"
    fake.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
    fake.chmod(0o755)
    Path(s.home_dir).mkdir(parents=True, exist_ok=True)

    def run(m, **env: str) -> list[str]:
        sh = launcher.render_launch_sh(
            s, m, "http://127.0.0.1:8700", claude=str(fake), token_cmd="echo tok"
        )
        full = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "TEAM_PLUGIN_CHANNEL": "0"}
        got = subprocess.run(
            ["bash", "-c", sh], env={**full, **env}, capture_output=True, text=True, timeout=30
        )
        assert got.returncode == 0, got.stderr
        return got.stdout.splitlines()

    for m in s.members:
        on = m.is_lead if setting is None else setting
        args = run(m)
        assert ("--remote-control" in args) is on, args
        if on:
            assert args[args.index("--remote-control") + 1] == f"agent-hub {m.agent_id}"
        assert "--remote-control" in run(m, TEAM_REMOTE_CONTROL="1")
        assert "--remote-control" not in run(m, TEAM_REMOTE_CONTROL="0")


def test_every_teams_lead_starts_with_remote_control_and_its_engineers_do_not(tmp_path):
    raw = payload(tmp_path)
    raw["team"]["id"] = "other-team"
    d = spec_dict_from_hub(raw)
    d["run_id"] = "R"
    s = parse_spec(d, (tmp_path.parent,))
    for m in s.members:
        sh = launcher.render_launch_sh(s, m, "http://127.0.0.1:8700")
        assert f"${{TEAM_REMOTE_CONTROL:-{int(m.is_lead)}}}" in sh
        assert f"--remote-control 'other-team {m.agent_id}'" in sh


def test_an_adopted_member_is_given_only_the_start_text_and_never_twice(tmp_path):
    d = spec_dict_from_hub(payload(tmp_path))
    d["run_id"] = "R"
    s = parse_spec(d, (tmp_path.parent,))
    m = next(x for x in s.members if x.agent_id == E1)
    md = launcher.member_dir(s, m)
    md.mkdir(parents=True)
    # the command line it was seen with had a --settings of an earlier launch: it is not carried over
    seen = identity.flags_of(
        f"claude --model sonnet --chrome --settings {md}/settings-adopted.json"
    )
    identity.write_record(md, "0" * 8 + "-0000-0000-0000-" + "0" * 12, "process", 1.0, seen)
    sh = launcher.write_member_files(s, m, "http://127.0.0.1:8700").read_text()
    assert sh.count("--settings") == 1 and f"--settings {md}/settings-adopted.json" in sh
    assert "--chrome" in sh and "--setting-sources" not in sh
    got = json.loads((md / "settings-adopted.json").read_text())
    assert list(got) == ["hooks"] and list(got["hooks"]) == ["SessionStart"]
    [hook] = got["hooks"]["SessionStart"][0]["hooks"]
    assert hook["command"].endswith("session_start.py --adopted")


def test_the_start_text_of_an_adopted_member_leaves_the_tasks_to_the_plugin_and_keeps_its_flags(
    tmp_path,
):
    team = tmp_path / ".agent-team"
    md = team / "members" / E1
    md.mkdir(parents=True)
    (team / f"RESUME_PLAN-{E1}.md").write_text("next: PLAN-MARKER\n")
    (team / "TEAM.md").write_text("TEAM-MARKER rules\n")
    sid = "11111111-2222-3333-4444-555555555555"
    identity.write_record(md, sid, "process", 1.0, ["--chrome"])
    env = {"PATH": os.environ["PATH"], "AGENT_TEAM_DIR": str(team), "AGENT_TEAM_AGENT": E1}
    got = subprocess.run(
        [sys.executable, str(launcher.HOOK_SRC), "--adopted"],
        input=json.dumps({"source": "compact", "session_id": sid}),
        env={**env, "BRAIN_INDEX_NOTE": "1", "HUB_TOKEN": "t", "HUB_URL": "http://127.0.0.1:9"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    text = json.loads(got.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "PLAN-MARKER" in text and "TEAM-MARKER" in text
    assert "## Your open tasks" not in text and len(text.encode()) < 9000
    record = identity.read_record(md)
    assert (record["source"], record["flags"]) == ("hook", ["--chrome"])
