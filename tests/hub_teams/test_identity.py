"""TASK-204: every team member comes back WITH its hub identity: restore of dead adopted windows (same session, same identity), the
identity check (anonymous or absent -> relaunch at idle only), the permission rules, and the facts the parsing rests on."""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hub_teams import dialogs, identity, launcher, trust
from hub_teams.hooks import session_start
from hub_teams.spec import Policies, parse_spec, spec_dict_from_hub
from hub_teams.supervisor import TeamSupervisor
from tests.hub_teams.test_adopted import E1, E2, LEAD, Rig, payload

SID = {LEAD: "aaaaaaaa-0000-0000-0000-000000000001", E1: "aaaaaaaa-0000-0000-0000-000000000002",
       E2: "aaaaaaaa-0000-0000-0000-000000000003"}  # fmt: skip
WIN = {LEAD: "lead", E1: "eng1", E2: "eng2"}
PROMPT = "❯ \n  ⏵⏵ bypass permissions on\n"


class Host:
    """A fake tmux + ps: windows hold at most one process; opening a window starts 'claude' from its launch.sh."""

    def __init__(self, home: Path) -> None:
        self.home = home
        self.sessions: dict[str, dict[str, int]] = {}
        self.procs: dict[int, identity.Proc] = {1: identity.Proc(1, 0, 9e6, "/sbin/launchd")}
        self.panes: dict[str, str] = {}
        self.styled: dict[
            str, str
        ] = {}  # `capture-pane -e` output per window, when a test gives one
        self.opened: list[str] = []
        self.killed: list[str] = []
        self.typed: list[Any] = []
        self.pid = 100

    # --- helpers
    def start(self, window: str, command: str, age: float = 600.0, session: str = "agent-infra"):
        self.pid += 1
        self.sessions.setdefault(session, {})[window] = self.pid
        self.procs[self.pid] = identity.Proc(self.pid, 1, age, command)
        self.panes[window] = PROMPT
        return self.pid

    def claude(self, agent: str, named: bool = True, sid: str | None = None, **kw: Any) -> int:
        md = self.home / ".agent-team" / "members" / agent
        flags = f" --mcp-config {md / 'mcp.json'}" if named else ""
        return self.start(WIN[agent], f"claude --resume {sid or SID[agent]} --model x{flags}", **kw)

    def die(self, window: str, session: str = "agent-infra") -> None:
        self.procs.pop(self.sessions[session].pop(window))
        if not self.sessions[session]:
            del self.sessions[session]

    def ps(self) -> list[identity.Proc]:
        return list(self.procs.values())

    # --- the tmux interface
    def has_session(self, s: str) -> bool:
        return s in self.sessions

    def windows(self, s: str) -> list[str]:
        return list(self.sessions.get(s, {}))

    def pane(self, s: str, w: str, lines: int = 60) -> str:
        return self.panes.get(w, "")

    def pane_styled(self, s: str, w: str, lines: int = 40) -> str:
        return self.styled.get(w) or self.panes.get(w, "")

    def pane_command(self, s: str, w: str) -> str:
        p = self.procs.get(self.sessions.get(s, {}).get(w, 0))
        return "claude" if p and identity.is_claude(p.command) else "bash"

    def pane_pid(self, s: str, w: str) -> int | None:
        return self.sessions.get(s, {}).get(w)

    def type(self, *a: Any, **_: Any) -> None:
        self.typed.append(a)

    def key(self, *a: Any) -> None:
        pass

    def new_session(self, s: str, w: str, cwd: str, cmd: str) -> bool:
        return self.new_window(s, w, cwd, cmd)

    def new_window(self, s: str, w: str, cwd: str, cmd: str) -> bool:
        sh = Path(cmd.split(" ", 1)[1])
        agent = sh.parent.name
        sid = sh.read_text().split("TEAM_SESSION_ID:-")[1].split("}")[0]
        self.claude(agent, sid=sid, age=1.0, session=s)
        self.opened.append(agent)
        return True

    def kill_window(self, s: str, w: str) -> None:
        self.killed.append(w)
        self.die(w, s)

    def kill_session(self, s: str) -> None:
        raise AssertionError("never kills a session")


class IdRig(Rig):
    def __init__(self, tmp: Path) -> None:
        super().__init__(tmp)
        self.tmp = tmp
        assert self.run().ok
        self.reg.set_status("agent-hub", "running")
        self.host = Host(self.home)
        self.live: dict[str, bool] | None = None
        self.logs: list[tuple[str, dict]] = []
        plain = self.hub.member_state

        def member_state(team, host, members, pause=None):
            plain(team, host, members, pause)
            return {"ok": True, "live": self.live if self.live is not None else {}}

        self.hub.member_state = member_state  # type: ignore[method-assign]
        self.projects = tmp / "projects" / "p"
        self.projects.mkdir(parents=True)
        for sid in SID.values():
            (self.projects / f"{sid}.jsonl").write_text("{}\n")
            os.utime(self.projects / f"{sid}.jsonl", (time.time() - 3600, time.time() - 3600))
        for a, sid in SID.items():
            identity.write_record(self.md(a), sid, "process", 1.0)
        self.launcher.t = self.host  # type: ignore[assignment]
        self.launcher._sleep = lambda s: None
        self.sup = self.supervisor()

    def supervisor(self) -> TeamSupervisor:
        return TeamSupervisor(
            "mini", self.hub, self.reg, self.launcher, self.prov, self.host,  # type: ignore[arg-type]
            self.tmp / "usage.json", self.tmp / "projects", (self.tmp,), clock=lambda: self.now,
            log=lambda e, kw: self.logs.append((e, kw)), procs=self.host.ps,
        )  # fmt: skip

    def md(self, agent: str) -> Path:
        return self.home / ".agent-team" / "members" / agent

    def tick(self, seconds: float = 0.0, step: float = 10.0) -> None:
        self.sup.tick()
        end = self.now + seconds
        while self.now < end:
            self.now += step
            self.sup.tick()

    def last_report(self) -> dict[str, dict]:
        return {m["agent_id"]: m for m in self.hub.states[-1][2]}


@pytest.fixture
def idrig(tmp_path):
    return IdRig(tmp_path)


# ------------------------------------------------------------------ restore
def test_a_lost_tmux_session_brings_every_member_back_as_the_same_session_with_its_identity(idrig):
    idrig.tick(10)
    assert idrig.host.opened == []  # not yet dead long enough
    idrig.tick(30)
    assert sorted(idrig.host.opened) == sorted(SID)
    for a, sid in SID.items():
        sh = (idrig.md(a) / "launch.sh").read_text()
        assert f"TEAM_SESSION_ID:-{sid}" in sh and "not starting a blank one" in sh
        p = idrig.host.procs[idrig.host.pane_pid("agent-infra", WIN[a])]
        assert identity.session_of(p.command) == sid and identity.has_identity(
            p.command, idrig.md(a) / "mcp.json"
        )
    assert not [c for c in idrig.hub.calls[3:] if c[0] in ("create_agent", "rotate", "revoke")]
    idrig.tick(120)
    assert len(idrig.host.opened) == 3 and idrig.host.killed == []


def test_one_dead_pane_is_restored_alone_and_a_restarted_supervisor_duplicates_nothing(idrig):
    for a in SID:
        idrig.host.claude(a)
    idrig.host.die("eng1")
    idrig.tick(40)
    assert idrig.host.opened == [E1] and idrig.host.killed == []
    idrig.sup = idrig.supervisor()
    idrig.tick(120)
    assert idrig.host.opened == [E1]


def test_a_shell_is_replaced_only_with_an_empty_command_line_for_five_minutes(idrig):
    for a in (LEAD, E2):
        idrig.host.claude(a)
    pid = idrig.host.start("eng1", "bash")
    idrig.host.procs[999] = identity.Proc(999, pid, 5, "ssh somewhere")
    idrig.host.panes["eng1"] = "me@mini agent-infra % "
    idrig.tick(600)
    assert idrig.host.opened == [] and idrig.host.killed == []  # something runs in it
    del idrig.host.procs[999]
    idrig.host.panes["eng1"] = "me@mini agent-infra % git push --forc"
    idrig.tick(900)
    assert idrig.host.opened == []  # half-typed
    idrig.host.panes["eng1"] = "me@mini agent-infra % "
    idrig.tick(280)
    assert idrig.host.opened == []  # 20 s is not enough for a window that exists
    idrig.tick(40)
    assert idrig.host.opened == [E1] and idrig.host.killed == ["eng1"]
    for empty in ("", "bash-3.2$ ", "x\n\n➜  ", "host% "):
        assert identity.shell_line_is_empty(empty), empty
    for busy in ("$ rm -rf x", "Enter password:", "host% vim", "building..."):
        assert not identity.shell_line_is_empty(busy), busy


def test_a_session_live_anywhere_is_never_resumed(idrig):
    idrig.host.claude(LEAD)
    # E1's session was taken with /resume in the lead's pane: no id on that command line, only the record says so
    identity.write_record(idrig.md(LEAD), SID[E1], "hook", time.time() + 10**9)
    (idrig.projects / f"{SID[E2]}.jsonl").write_text(
        "{}\n"
    )  # E2's transcript was just written by someone
    idrig.tick(60)
    assert idrig.host.opened == []
    reasons = {kw["member"]: kw["reason"] for e, kw in idrig.logs if e == "restore_skipped"}
    assert "live in lead" in reasons[E1] and "last minute" in reasons[E2]
    os.utime(idrig.projects / f"{SID[E2]}.jsonl", (time.time() - 120, time.time() - 120))
    idrig.tick(20)
    assert idrig.host.opened == [E2]


def test_an_identity_relaunch_waits_while_the_session_is_open_elsewhere(idrig):
    idrig.host.claude(LEAD)
    idrig.host.claude(E2)
    idrig.host.claude(E1, named=False)
    idrig.host.start("other", f"claude --resume {SID[E1]}", session="other")
    idrig.tick(300)
    assert idrig.host.opened == [] and idrig.host.killed == []
    idrig.host.die("other", "other")
    idrig.tick(20)
    assert idrig.host.opened == [E1]


def test_any_faint_placeholder_counts_as_empty_and_typed_text_does_not():
    # captured from an idle 2.1.332 pane: the suggestion is SGR 2
    idle = "\x1b[39m❯\xa0\x1b[2mwhats the update\x1b[0m\n──\n"
    assert identity.input_is_empty(idle)
    assert identity.input_is_empty("\x1b[39m❯\xa0\x1b[2;38;5;244many words at all\x1b[22m  \n")
    for typed in ("\x1b[39m❯\xa0whats the update\n", "❯ ru\x1b[2mn the tests\x1b[0m\n",
                  "\x1b[38;2;2;2;2m❯ coloured, not faint\x1b[0m\n", "❯ 1. Yes\n"):  # fmt: skip
        assert not identity.input_is_empty(typed), typed


def test_lost_for_fifteen_minutes_without_going_idle_is_said_once(idrig):
    idrig.host.claude(LEAD, named=False)
    idrig.host.claude(E1, named=False)
    idrig.host.claude(E2)
    for w in ("lead", "eng1"):
        idrig.host.panes[w] = "❯ half a sentence\n"
    idrig.tick(880)
    assert not [d for _, _, d in idrig.hub.dms if d.get("kind") == "team_identity_lost"]
    idrig.tick(600)
    told = sorted(to for to, _, d in idrig.hub.dms if d.get("kind") == "team_identity_lost")
    assert told == ["ayman", LEAD] and idrig.host.opened == []


def test_no_restore_without_a_resumable_session_when_held_or_when_it_runs_elsewhere(idrig):
    idrig.host.claude(LEAD)
    (idrig.projects / f"{SID[E1]}.jsonl").unlink()  # nothing to resume: never a blank session
    idrig.host.start("elsewhere", f"claude --resume {SID[E2]}", session="other")
    idrig.tick(60)
    assert idrig.host.opened == []
    skipped = [kw["member"] for e, kw in idrig.logs if e == "restore_skipped"]
    assert sorted(skipped) == [E1, E2]  # said once each
    (idrig.home / ".agent-team" / "NO_RESTORE").touch()
    idrig.host.die("elsewhere", "other")
    idrig.tick(60)
    assert idrig.host.opened == []
    (idrig.home / ".agent-team" / "NO_RESTORE").unlink()
    idrig.tick(10)
    assert idrig.host.opened == [E2]


def test_a_stopped_adopted_team_is_not_restored(idrig):
    idrig.reg.set_status("agent-hub", "stopped")
    idrig.tick(90)
    assert idrig.host.opened == []


# ------------------------------------------------------------------ identity
def test_an_anonymous_member_is_reported_lost_and_relaunched_only_after_idle_with_empty_input(
    idrig,
):
    idrig.host.claude(LEAD)
    idrig.host.claude(E2)
    idrig.host.claude(E1, named=False)
    idrig.host.panes["eng1"] = "✢ Working… (3s · esc to interrupt)\n" + PROMPT
    idrig.tick(180)
    assert idrig.host.opened == [] and idrig.last_report()[E1]["identity"] == "lost"
    assert idrig.last_report()[E2]["identity"] == "ok"
    idrig.host.panes["eng1"] = "❯ half a sentence Ayman is typ\n"
    idrig.tick(180)
    assert idrig.host.opened == []
    idrig.host.panes["eng1"] = PROMPT
    idrig.tick(50)
    assert idrig.host.opened == []  # not idle long enough
    idrig.tick(40)
    assert idrig.host.opened == [E1] and idrig.host.killed == ["eng1"] and idrig.host.typed == []
    assert [m for _, _, ms in idrig.hub.states for m in ms if m.get("identity_relaunched")][0][
        "agent_id"
    ] == E1
    idrig.tick(300)
    assert idrig.host.opened == [E1] and idrig.last_report()[E1]["identity"] == "ok"
    told = [m for _, _, ms in idrig.hub.states for m in ms if m.get("identity_relaunched")]
    assert len(told) == 1


def test_identity_relaunches_stop_after_two_an_hour(idrig):
    idrig.host.claude(LEAD)
    idrig.host.claude(E2)
    for _ in range(4):
        if "eng1" in idrig.host.windows("agent-infra"):
            idrig.host.die("eng1")
        idrig.host.claude(E1, named=False)
        idrig.tick(100)
    assert idrig.host.opened == [E1, E1]
    assert [e for e, _ in idrig.logs].count("identity_gave_up") == 1


def test_a_live_member_is_never_replaced_when_its_token_cannot_be_found(idrig):
    idrig.host.claude(LEAD)
    idrig.host.claude(E2)
    idrig.host.claude(E1, named=False)
    idrig.launcher.token_cmd = "false"
    idrig.tick(600)
    assert idrig.host.opened == [] and idrig.host.killed == []
    assert [kw["member"] for e, kw in idrig.logs if e == "identity_gave_up"] == [E1]
    idrig.launcher.token_cmd = "echo t"
    idrig.tick(20)
    assert idrig.host.opened == [E1]


def test_absent_from_the_hub_needs_two_minutes_and_a_teammate_who_is_there(idrig):
    for a in SID:
        idrig.host.claude(a)
    idrig.live = {a: False for a in SID}  # the hub (or the network), not the member
    idrig.tick(600)
    assert idrig.host.opened == [] and idrig.last_report()[E1]["identity"] == "ok"
    idrig.live = {}  # hub paused: it says nothing
    idrig.tick(300)
    assert idrig.host.opened == []
    idrig.live = {LEAD: True, E1: False, E2: True}
    idrig.tick(100)
    assert idrig.host.opened == []
    idrig.tick(200)
    assert idrig.host.opened == [E1]


def test_managed_members_get_the_same_identity_check(idrig):
    d = spec_dict_from_hub(payload(idrig.home))
    d.update(mode="managed", tmux_session="", run_id="R")
    d["home_dir"] = str(idrig.home)
    spec = parse_spec(d, (idrig.tmp,))
    idrig.reg.save(spec, "running")
    session = spec.tmux_session
    for m in spec.members:
        md = launcher.member_dir(spec, m)
        named = "" if m.agent_id == E1 else f" --mcp-config {md / 'mcp.json'}"
        idrig.host.start(m.window, f"claude --resume {SID[m.agent_id]}{named}", session=session)
    started: list[tuple[str, str]] = []
    idrig.launcher.start_member = lambda s, m: started.append((m.agent_id, m.session_id)) or False  # type: ignore[method-assign]
    idrig.tick(90)
    assert started == [(E1, SID[E1])]


# ------------------------------------------------------------------ the generated script, the hook, the parsing
def test_launch_script_reads_the_lead_item_in_place_and_resume_only_refuses_a_blank_session(
    idrig, tmp_path, monkeypatch
):
    monkeypatch.setattr(launcher.stores, "PLATFORM", "darwin")  # the Keychain, also on a Linux host
    spec = idrig.reg.load("agent-hub")[0]  # type: ignore[index]
    sh = launcher.render_launch_sh(
        spec, spec.member(LEAD), "http://127.0.0.1:8700", resume_only=True
    )
    assert (
        "-s agent-hub-team -a lead -w" in sh
        and "|| security find-generic-password -s agent-hub-lead -a mini -w" in sh
    )
    eng = launcher.render_launch_sh(spec, spec.member(E1), "http://127.0.0.1:8700")
    assert (
        "agent-hub-agent-hub-eng1" not in eng
    )  # only an identity that predates the team has a second place
    f = tmp_path / "launch.sh"
    f.write_text(launcher.render_launch_sh(spec, spec.member(E1), "http://127.0.0.1:8700", "echo", "echo t-{agent}", True)
                 .replace("sleep 30", "true"))  # fmt: skip
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}
    r = subprocess.run(["bash", str(f)], capture_output=True, text=True, env=env, timeout=20)
    assert r.returncode == 4 and "not starting a blank one" in r.stdout
    r = subprocess.run(
        ["bash", str(f)],
        capture_output=True,
        text=True,
        env={**env, "TEAM_NEW_SESSION": "1"},
        timeout=20,
    )
    assert r.returncode == 0 and "--session-id" in r.stdout


def test_the_hook_records_the_session_and_a_newer_hook_record_beats_the_command_line(idrig):
    md = idrig.md(E1)
    new = "bbbbbbbb-0000-0000-0000-000000000009"
    session_start.record_session(idrig.home / ".agent-team", E1, new)
    assert identity.read_record(md)["session_id"] == new
    proc = identity.Proc(1, 0, 100.0, f"claude --resume {SID[E1]}")
    identity.learn_session(md, proc, time.time())
    assert identity.read_record(md)["session_id"] == new  # /clear since the process started
    identity.learn_session(
        md, identity.Proc(2, 0, 0.0, f"claude --resume {SID[E1]}"), time.time() + 3600
    )
    assert identity.read_record(md)["session_id"] == SID[E1]
    for bad in ("../x", "x" * 36, ""):
        session_start.record_session(idrig.home / ".agent-team", E1, bad)
        session_start.record_session(idrig.home / ".agent-team", bad, new)
    assert identity.read_record(md)["session_id"] == SID[E1]
    assert not (idrig.home / ".agent-team" / "x").exists()


def test_process_facts():
    ps = identity.parse_ps(
        "  10     1 01-02:03:04 bash /x/.claude/overnight/lead-handoff.sh\n"
        "  11    10       05:00 claude hello --resume " + SID[LEAD] + "\n"
        "  12    11       00:01 claude -p child\n  13     1       00:02 python /x/claude-code/scripts/hub_hook.py\n"
    )
    assert ps[0].age_s == 93784
    assert identity.claude_under(ps, 10).pid == 11  # type: ignore[union-attr]
    assert identity.claude_under(ps, 13) is None and identity.claude_under(ps, None) is None
    assert identity.session_of(ps[1].command) == SID[LEAD]
    assert (
        identity.running_elsewhere(ps, SID[LEAD]) == 11
        and identity.running_elsewhere(ps, SID[E1]) is None
    )
    assert identity.has_identity("claude --mcp-config /a/mcp.json", Path("/a/mcp.json"))
    assert not identity.has_identity("claude --mcp-config /b/mcp.json", Path("/a/mcp.json"))
    assert identity.input_is_empty("x\n│ ❯                │\n") and identity.input_is_empty(
        '❯ Try "fix lint"\n'
    )
    for pane in ("❯ rm", "❯ 1. Yes\n  2. No", "no prompt here", ""):
        assert not identity.input_is_empty(pane)


def test_restore_member_is_the_only_way_into_an_adopted_window(idrig):
    spec = idrig.reg.load("agent-hub")[0]  # type: ignore[index]
    for call in (lambda: idrig.launcher.start_member(spec, spec.member(E1)), lambda: idrig.launcher.launch(spec),
                 lambda: idrig.launcher.stop(spec)):  # fmt: skip
        with pytest.raises(launcher.AdoptedTeam):
            call()
    assert idrig.host.opened == [] and idrig.host.killed == []


# ------------------------------------------------------------------ lead review: same launch profile (M1), no unnoticed dialog (M2)
def test_an_adopted_member_comes_back_with_its_own_profile_plus_identity_and_managed_keeps_the_launchers(
    idrig,
):
    spec = idrig.reg.load("agent-hub")[0]  # type: ignore[index]
    m = spec.member(LEAD)
    sh = launcher.render_launch_sh(spec, m, "http://127.0.0.1:8700", resume_only=True)
    run = sh[sh.index("\nexec ") :]
    assert "--model opus --dangerously-skip-permissions" in run
    assert (
        f"--mcp-config {idrig.md(LEAD) / 'mcp.json'}" in run and "development-channels" not in run
    )
    on = launcher.render_launch_sh(
        spec, m, "http://127.0.0.1:8700", resume_only=True, dev_channel=True
    )
    assert (
        f"--mcp-config {idrig.md(LEAD) / 'mcp.json'} --dangerously-load-development-channels server:hub"
        in on[on.index("\nexec ") :]
    )
    for restricting in ("--strict-mcp-config", "--setting-sources", "--effort"):
        assert restricting not in run
    # the one settings file it takes adds the team's start text and restricts nothing
    assert run.count("--settings ") == 1
    assert f"--settings {idrig.md(LEAD) / 'settings-adopted.json'}" in run
    assert set(launcher.adopted_settings(spec)) == {"hooks"}
    assert "unset CLAUDECODE" in sh and "CLAUDE_CODE_RESUME_THRESHOLD_MINUTES=100000000" in sh
    # the flags it was last seen running with win over the spec
    proc = identity.Proc(
        7,
        1,
        10,
        f"claude hi --model x --resume {SID[LEAD]} --model claude-opus-5-5 --chrome --dangerously-skip-permissions",
    )
    identity.learn_session(idrig.md(LEAD), proc, 100.0)
    run = launcher.render_launch_sh(spec, m, "http://127.0.0.1:8700", resume_only=True)
    assert "--model claude-opus-5-5 --dangerously-skip-permissions --chrome" in run
    identity.write_record(
        idrig.md(LEAD), SID[LEAD], "process", 1.0, ["--model", "$(rm -rf x)", "--evil"]
    )
    assert (
        identity.read_record(idrig.md(LEAD))["flags"] == []
    )  # a tampered record cannot reach the shell
    d = spec_dict_from_hub(payload(idrig.home))
    d.update(mode="managed", tmux_session="", run_id="R", home_dir=str(idrig.home))
    managed = parse_spec(d, (idrig.tmp,))
    sh = launcher.render_launch_sh(managed, managed.member(E1), "http://127.0.0.1:8700")
    assert "--setting-sources project,local" in sh and "--strict-mcp-config" in sh
    assert "development-channels" not in sh
    on = launcher.render_launch_sh(managed, managed.member(E1), "http://x", dev_channel=True)
    assert "--dangerously-load-development-channels server:hub" in on


RULE = "─" * 60 + "\n"
RESUME = (
    RULE
    + """  This session is 3h 2m old and 240k tokens.
  Resuming the full session uses a lot of your usage limits. Resuming from a summary uses less.
  ❯ 1. Resume from summary (instant, recommended)
    2. Resume full session as-is
    3. Don't ask again
  Enter to confirm · Esc to cancel
"""
)
QUOTA = (
    RULE
    + """  This conversation has been inactive for 5h and is 300k tokens long.
    Resume
  ❯ Start a new conversation  Claude can look this one up if you refer to it later
  Esc to dismiss
"""
)
# captured from Claude Code 2.1.332 in the scratch proof
CHANNELS = (
    RULE
    + """  WARNING: Loading development channels
  --dangerously-load-development-channels is for local channel development only. Do not use this option to run
  channels you have downloaded off the internet.
  Please use --channels to run a list of approved channels.
  Channels: server:hub
  ❯ 1. I am using this for local development
    2. Exit
  Enter to confirm · Esc to cancel
"""
)
TRUST = """  Do you trust the files in this folder?
    No, exit
  ❯ Yes, I trust this folder
  Enter to confirm · Esc to cancel
"""
BYPASS = """  WARNING: Claude Code running in Bypass Permissions mode
  ❯ 1. No, exit
    2. Yes, I accept
  Enter to confirm · Esc to cancel
"""
MCP = """  2 new MCP servers found in this project
  ❯ [✔] hub
    [ ] brain
      Enable selected
  Space to select · Enter to confirm
"""
INPUT_BOX = "─" * 60 + "\n❯ \n" + "─" * 60 + "\n  ⏵⏵ bypass permissions on (shift+tab to cycle)\n"


def press(pane: str) -> tuple[str, list[str]]:
    keys: list[str] = []
    return dialogs.answer_once(pane, keys.append, lambda s: None), keys


def test_only_the_resume_prompts_and_our_own_channel_warning_are_ever_answered():
    assert press(RESUME) == ("resume", ["Down", "Enter"])
    assert press(QUOTA) == ("resume", ["Up", "Enter"])
    assert press(CHANNELS) == ("channels", ["Enter"])
    assert press(CHANNELS.replace("server:hub", "server:hub, server:evil")) == ("", [])
    assert press(CHANNELS.replace("server:hub", "server:other")) == ("", [])
    for permission in (
        TRUST,
        BYPASS,
        MCP,
        "Do you want to proceed?\n❯ 1. Yes\n  2. No\nEsc to cancel",
    ):
        assert press(permission) == ("", []) and dialogs.showing_dialog(permission)
        assert not dialogs.settle(
            lambda p=permission: p,
            lambda k: pytest.fail(k),
            sleep=lambda s: None,
            poll=0,
            timeout=0.01,
        )


def test_a_transcript_quoting_any_of_those_prompts_presses_nothing_and_is_a_normal_prompt():
    for quoted in (
        RESUME,
        QUOTA,
        CHANNELS,
        TRUST,
        BYPASS,
        MCP,
        "No, exit\nYes, I trust this folder",
    ):
        pane = "⏺ The screen said:\n" + quoted + "⏺ done\n" + INPUT_BOX
        assert press(pane) == ("", []), quoted
        assert not dialogs.showing_dialog(pane) and dialogs.at_prompt(pane)


def test_a_restart_walks_its_dialogs_to_the_prompt():
    screens, n, seen = [CHANNELS, RESUME, INPUT_BOX], {"i": 0}, []

    def key(k):
        n["i"] += k == "Enter"

    assert dialogs.settle(
        lambda: screens[min(n["i"], 2)], key, sleep=lambda s: None, poll=0, on_dialog=seen.append
    )
    assert seen == ["channels", "resume"]


def test_the_wait_for_a_prompt_gives_up_when_the_member_is_gone():
    """A member that died while starting never shows a prompt, and the supervisor does nothing else while it waits."""
    now = {"t": 0.0}

    def sleep(s):
        now["t"] += s

    def wait(gone):
        now["t"] = 0.0
        return dialogs.settle(
            lambda: "", lambda k: None, clock=lambda: now["t"], sleep=sleep, gone=gone
        )

    assert not wait(lambda: True) and dialogs.GONE_S <= now["t"] < dialogs.GONE_S + 5
    assert not wait(lambda: False) and now["t"] >= 90  # alive and slow: the whole wait, as before
    # the launch script's shell for a few seconds is not "gone"
    assert not wait(lambda: now["t"] < 5) and now["t"] >= 90


def test_trust_is_written_for_the_teams_own_folder_only_and_bypass_is_a_setting(idrig, tmp_path):
    cfg = tmp_path / "claude.json"
    cfg.write_text(json.dumps({"keep": 1, "projects": {"/x": {"hasTrustDialogAccepted": False}}}))
    cfg.chmod(0o640)
    assert trust.ensure_trusted(idrig.home, cfg) and not trust.ensure_trusted(idrig.home, cfg)
    d = json.loads(cfg.read_text())
    assert d["keep"] == 1 and d["projects"]["/x"] == {"hasTrustDialogAccepted": False}
    assert d["projects"][os.path.realpath(idrig.home)] == {"hasTrustDialogAccepted": True}
    assert cfg.stat().st_mode & 0o777 == 0o640 and "enabledMcpjsonServers" not in cfg.read_text()
    for refused in (Path.home(), Path.home().parent, Path("/"), tmp_path / "missing"):
        assert not trust.ensure_trusted(refused, cfg)
    cfg.write_text("{broken")
    assert not trust.ensure_trusted(idrig.home, cfg) and cfg.read_text() == "{broken"
    assert trust.config_path() is None  # a test run never writes the real config
    spec = idrig.reg.load("agent-hub")[0]  # type: ignore[index]
    s = launcher.render_settings(spec, spec.member(E1))
    assert s["skipDangerousModePermissionPrompt"] is True and "enableAllProjectMcpServers" not in s


def test_starting_a_member_pre_trusts_its_home(idrig, tmp_path, monkeypatch):
    cfg = tmp_path / "claude.json"
    monkeypatch.setenv("TEAM_CLAUDE_CONFIG", str(cfg))
    idrig.tick(40)
    assert (
        idrig.host.opened and json.loads(cfg.read_text())["projects"][os.path.realpath(idrig.home)]
    )


def test_a_member_at_a_dialog_is_said_out_loud_once_after_two_minutes(idrig):
    for a in SID:
        idrig.host.claude(a)
    menu = TRUST
    idrig.host.panes["eng1"] = menu
    idrig.host.panes["lead"] = menu
    idrig.tick(100)
    assert idrig.hub.dms == []
    idrig.tick(400)
    assert sorted(to for to, _, d in idrig.hub.dms if d.get("kind") == "team_member_dialog") == [
        "ayman",
        LEAD,
    ]
    assert idrig.host.typed == [] and idrig.host.killed == []
    idrig.host.panes["eng1"] = PROMPT
    idrig.tick(20)
    idrig.host.panes["eng1"] = menu  # a new episode is said again
    idrig.tick(200)
    assert [to for to, _, d in idrig.hub.dms if d.get("agent_id") == E1] == [LEAD, LEAD]
    assert {d["dialog"] for _, _, d in idrig.hub.dms} == {"trust"}  # said in the general words
    assert all("It needs a keypress there." in said for _, said, _ in idrig.hub.dms)
    idrig.host.panes["eng1"] = PROMPT
    idrig.tick(20)
    idrig.host.panes["eng1"] = "Do you want to proceed?\n❯ 1. Yes\n  2. No\nEsc to cancel"
    idrig.tick(200)
    to, said, data = idrig.hub.dms[-1]
    assert (to, data["dialog"]) == (LEAD, "permission") and "stuck at a permission prompt" in said
    assert idrig.host.typed == [] and idrig.host.killed == []


# ------------------------------------------------------------------ deploy blockers: the config file and multi-line input
def _config(tmp_path, **extra):
    cfg = tmp_path / "claude.json"
    cfg.write_text(json.dumps({"mine": 1, "projects": {}, **extra}))
    cfg.chmod(0o600)
    return cfg


def test_a_write_by_someone_else_between_read_and_rename_is_never_lost(
    idrig, tmp_path, monkeypatch
):
    cfg, real = _config(tmp_path), os.path.realpath(idrig.home)
    hits = {"n": 0}

    def other_writer():
        hits["n"] += 1
        if hits["n"] <= 2:
            d = json.loads(cfg.read_text())
            d[f"theirs{hits['n']}"] = "x" * hits["n"]
            cfg.write_text(json.dumps(d))

    monkeypatch.setattr(trust, "_before_commit", other_writer)
    assert trust.ensure_trusted(idrig.home, cfg) and hits["n"] == 3
    d = json.loads(cfg.read_text())
    assert (d["mine"], d["theirs1"], d["theirs2"]) == (1, "x", "xx")
    assert d["projects"][real]["hasTrustDialogAccepted"] is True
    assert not list(tmp_path.glob("claude.json.jarvis-tmp-*"))


def test_a_file_that_keeps_changing_is_given_up_on_and_left_as_theirs(idrig, tmp_path, monkeypatch):
    cfg, n = _config(tmp_path), {"n": 0}

    def busy_writer():
        n["n"] += 1
        cfg.write_text(json.dumps({"theirs": "y" * n["n"]}))

    monkeypatch.setattr(trust, "_before_commit", busy_writer)
    assert not trust.ensure_trusted(idrig.home, cfg)
    assert n["n"] == 5 and json.loads(cfg.read_text()) == {"theirs": "y" * 5}
    assert not list(tmp_path.glob("claude.json.jarvis-tmp-*"))


def test_no_write_when_already_trusted_backups_are_kept_to_five_and_a_symlink_stays(
    idrig, tmp_path
):
    real = os.path.realpath(idrig.home)
    cfg = _config(tmp_path)
    link = tmp_path / "link.json"
    link.symlink_to(cfg)
    assert trust.ensure_trusted(idrig.home, link) and link.is_symlink()
    before = (cfg.stat().st_mtime_ns, cfg.stat().st_ino)
    assert (
        not trust.ensure_trusted(idrig.home, cfg)
        and (cfg.stat().st_mtime_ns, cfg.stat().st_ino) == before
    )
    for i in range(8):
        cfg.write_text(json.dumps({"round": i, "projects": {}}))
        assert trust.ensure_trusted(idrig.home, cfg)
    backups = sorted(tmp_path.glob("claude.json.jarvis-bak-*"))
    assert [json.loads(b.read_text())["round"] for b in backups] == [3, 4, 5, 6, 7]
    assert (
        all(b.stat().st_mode & 0o777 == 0o600 for b in backups)
        and json.loads(cfg.read_text())["projects"][real]
    )


def test_with_a_writer_running_alongside_the_file_stays_whole(idrig, tmp_path):
    cfg, stop = _config(tmp_path, keep="k" * 20000), threading.Event()

    def writer():
        i = 0
        while not stop.is_set():
            i += 1
            d = json.loads(cfg.read_text())
            d["theirs"] = i
            t = cfg.with_name("writer.tmp")
            t.write_text(json.dumps(d))
            os.replace(t, cfg)
            time.sleep(0.01)

    th = threading.Thread(target=writer)
    th.start()
    try:
        for i in range(10):
            home = tmp_path / f"team{i}"
            home.mkdir()
            trust.ensure_trusted(home, cfg)
            d = json.loads(cfg.read_text())
            assert d["mine"] == 1 and d["keep"] == "k" * 20000
    finally:
        stop.set()
        th.join(10)


def test_text_typed_on_a_later_line_of_the_input_box_is_not_empty():
    box = "─" * 40 + "\n❯ {}\n{}" + "─" * 40 + "\n  me ~/x | ctx 3%\n  ⏵⏵ bypass permissions on\n"
    assert identity.input_is_empty(box.format("", "")) and identity.input_is_empty(
        box.format("", "\n  \n")
    )
    assert identity.input_is_empty(box.format("\x1b[2ma long suggestion that\n  wraps\x1b[0m", ""))
    assert not identity.input_is_empty(box.format("", "  rm the old branch\n"))
    assert not identity.input_is_empty(box.format("", "\n  third line\n"))
    assert not identity.input_is_empty("❯ \n  half a thought\n  ⏵⏵ bypass permissions on\n")


def test_the_shared_lock_is_the_one_jarvis_takes_and_holds_our_write_back(
    idrig, tmp_path, monkeypatch
):
    cfg = _config(tmp_path)
    fd = os.open(f"{cfg}.jarvis-lock", os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)  # the other writer is at work
        monkeypatch.setattr(trust, "LOCK_WAIT_S", 0.2)
        assert not trust.ensure_trusted(idrig.home, cfg) and "hasTrust" not in cfg.read_text()
        monkeypatch.setattr(trust, "LOCK_WAIT_S", 5.0)
        done: list[bool | None] = []
        th = threading.Thread(target=lambda: done.append(trust.ensure_trusted(idrig.home, cfg)))
        th.start()
        time.sleep(0.2)
        assert not done
        fcntl.flock(fd, fcntl.LOCK_UN)
        th.join(10)
        assert done == [True]
    finally:
        os.close(fd)


def test_claude_codes_own_lock_is_taken_first_waited_for_and_released(idrig, tmp_path, monkeypatch):
    cfg = _config(tmp_path)
    lock = tmp_path / "claude.json.lock"
    order: list[tuple[bool, bool]] = []

    def inside():
        fd = os.open(f"{cfg}.jarvis-lock", os.O_WRONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            held = False
        except BlockingIOError:
            held = True
        finally:
            os.close(fd)
        order.append((lock.is_dir(), held))

    monkeypatch.setattr(trust, "_before_commit", inside)
    assert trust.ensure_trusted(idrig.home, cfg) and order == [(True, True)] and not lock.exists()
    other = tmp_path / "team2"
    other.mkdir()
    lock.mkdir()  # a live Claude Code holds it (fresh): wait, give up, leave it
    monkeypatch.setattr(trust, "CLAUDE_LOCK_WAIT_S", 0.2)
    assert (
        not trust.ensure_trusted(other, cfg)
        and lock.is_dir()
        and os.path.realpath(other) not in cfg.read_text()
    )
    os.utime(lock, (time.time() - 8, time.time() - 8))
    assert (
        not trust.ensure_trusted(other, cfg) and lock.is_dir()
    )  # 8 s old is not stale by Claude's rule
    os.utime(lock, (time.time() - 11, time.time() - 11))
    assert trust.ensure_trusted(other, cfg) and not lock.exists()
    third = tmp_path / "team3"
    third.mkdir()
    lock.write_text("not a lock directory")
    os.utime(lock, (time.time() - 99, time.time() - 99))
    assert not trust.ensure_trusted(third, cfg) and lock.read_text() == "not a lock directory"
    lock.unlink()
    assert (
        not trust.ensure_trusted(other, cfg) and not lock.exists()
    )  # already trusted: no lock taken, nothing written


def test_nothing_is_renamed_after_the_hold_limit_or_when_our_lock_was_taken_over(
    idrig, tmp_path, monkeypatch
):
    cfg = _config(tmp_path)
    before = cfg.read_text()
    lock = tmp_path / "claude.json.lock"
    monkeypatch.setattr(trust, "HOLD_MAX_S", 0.1)
    monkeypatch.setattr(trust, "_before_commit", lambda: time.sleep(0.2))
    assert (
        not trust.ensure_trusted(idrig.home, cfg)
        and cfg.read_text() == before
        and not lock.exists()
    )
    monkeypatch.setattr(trust, "HOLD_MAX_S", 2.0)

    def taken_over():
        os.rmdir(lock)
        (tmp_path / "keep-inode").mkdir(exist_ok=True)
        os.mkdir(lock)

    monkeypatch.setattr(trust, "_before_commit", taken_over)
    assert not trust.ensure_trusted(idrig.home, cfg) and cfg.read_text() == before
    assert lock.is_dir()  # theirs: not ours to remove
    assert not list(tmp_path.glob("claude.json.jarvis-tmp-*"))


def test_only_our_own_old_temp_leftovers_are_swept(idrig, tmp_path):
    cfg = _config(tmp_path)
    old = time.time() - 120
    mine = tmp_path / "claude.json.jarvis-tmp-ab12cd34.tmp"
    young = tmp_path / "claude.json.jarvis-tmp-zz99zz99.tmp"
    others = [
        tmp_path / n
        for n in (
            "claude.json.tmp.4242.17900",
            "claude.json.ab12cd34.tmp",
            "other.json.jarvis-tmp-x.tmp",
        )
    ]
    for f in (mine, young, *others):
        f.write_text("x")
        if f != young:
            os.utime(f, (old, old))
    assert trust.ensure_trusted(idrig.home, cfg)
    assert not mine.exists() and young.exists() and all(f.exists() for f in others)


def test_the_shared_steps_numbers_names_and_busy_answers(idrig, tmp_path, monkeypatch):
    assert (
        trust.CLAUDE_LOCK_WAIT_S,
        trust.CLAUDE_LOCK_STALE_S,
        trust.LOCK_WAIT_S,
        trust.HOLD_MAX_S,
    ) == (2.0, 10.0, 1.0, 2.0)
    assert (trust.TRIES, trust.BACKUPS, trust.TMP_LEFTOVER_S) == (5, 5, 60.0)
    cfg = _config(tmp_path)
    made: list[str] = []
    monkeypatch.setattr(
        trust, "_before_commit", lambda: made.extend(p.name for p in tmp_path.iterdir())
    )
    assert (
        trust.ensure_trusted(idrig.home, cfg) is True
        and trust.ensure_trusted(idrig.home, cfg) is False
    )  # step 0
    assert any(
        n.startswith("claude.json.jarvis-tmp-") and n.endswith(".tmp") for n in made
    )  # step 4
    bak = [n for n in made if n.startswith("claude.json.jarvis-bak-")]
    assert (
        len(bak) == 1
        and bak[0].endswith("Z")
        and "claude.json.lock" in made
        and "claude.json.jarvis-lock" in made
    )
    # Claude's lock is beside the path AS GIVEN, the shared one beside the real file
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    target = real_dir / "c.json"
    target.write_text("{}")
    link = tmp_path / "given.json"
    link.symlink_to(target)
    made.clear()
    seen: list[tuple[bool, bool]] = []
    monkeypatch.setattr(trust, "_before_commit",
                        lambda: seen.append(((tmp_path / "given.json.lock").is_dir(), (real_dir / "c.json.jarvis-lock").exists())))  # fmt: skip
    assert trust.ensure_trusted(idrig.home, link) is True and seen == [(True, True)]
    # busy: Claude's lock held for the whole wait, or ours: None, nothing written, and our lock directory given back
    home = tmp_path / "t4"
    home.mkdir()
    before = cfg.read_text()
    monkeypatch.setattr(trust, "CLAUDE_LOCK_WAIT_S", 0.1)
    (tmp_path / "claude.json.lock").mkdir()
    assert trust.ensure_trusted(home, cfg) is None and cfg.read_text() == before
    (tmp_path / "claude.json.lock").rmdir()
    monkeypatch.setattr(trust, "LOCK_WAIT_S", 0.1)
    fd = os.open(f"{cfg}.jarvis-lock", os.O_WRONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        assert (
            trust.ensure_trusted(home, cfg) is None and not (tmp_path / "claude.json.lock").exists()
        )
    finally:
        os.close(fd)


def test_a_busy_config_defers_the_start_and_replaces_nothing(idrig, tmp_path, monkeypatch):
    idrig.host.claude(LEAD)
    idrig.host.claude(E2)
    idrig.host.claude(E1, named=False)
    monkeypatch.setattr(trust, "ensure_trusted", lambda *a, **k: None)
    idrig.tick(120)
    assert idrig.host.opened == [] and idrig.host.killed == []


def test_a_model_restart_stays_queued_until_the_start_succeeds(idrig):
    d = spec_dict_from_hub(payload(idrig.home))
    d.update(mode="managed", tmux_session="", run_id="R", home_dir=str(idrig.home))
    spec = parse_spec(d, (idrig.tmp,))
    idrig.reg.save(spec, "running")
    for m in spec.members:
        named = f" --mcp-config {launcher.member_dir(spec, m) / 'mcp.json'}"
        idrig.host.start(
            m.window, f"claude --resume {SID[m.agent_id]}{named}", session=spec.tmux_session
        )
    idrig.reg.save_memory("agent-hub", {"restart_at_idle": [E1]})
    answers, calls = [False, False, True], []
    idrig.launcher.start_member = lambda s, m: calls.append(m.agent_id) or answers.pop(0)  # type: ignore[method-assign]
    idrig.launcher.settle_member = lambda s, m: True  # type: ignore[method-assign]
    idrig.tick()
    assert calls == [E1] and idrig.reg.memory("agent-hub")["restart_at_idle"] == [E1]
    idrig.tick(40)
    assert calls == [E1] * 3 and idrig.reg.memory("agent-hub")["restart_at_idle"] == []
    assert [e for e, _ in idrig.logs].count("model_restart") == 1


def test_only_a_busy_member_is_reported_blocked_in_a_long_command(idrig, monkeypatch):
    """TASK-214: a member killed mid-call and resumed keeps an unanswered call in its transcript while it sits idle."""
    monkeypatch.setattr(idrig.sup, "_blocked_s", lambda spec, agent_id: 400)
    facts = [
        {"agent_id": a, "state": s, "ctx_pct": None}
        for a, s in ((E1, "busy"), (E2, "idle"), (LEAD, "down"))
    ]
    spec: Any = SimpleNamespace(slug="agent-hub", members=[], policies=Policies())
    idrig.sup._report(spec, idrig.now, "running", facts)
    assert {a: f.get("blocked_s") for a, f in idrig.last_report().items()} == {
        E1: 400,
        E2: None,
        LEAD: None,
    }
