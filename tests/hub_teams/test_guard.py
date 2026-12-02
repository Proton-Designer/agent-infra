"""RUNAWAY-GUARD A + D: what a member's command leaves running is reaped (and only that); the core runs above team work."""

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from hub_teams import guard, launcher
from hub_teams.registry import Registry
from hub_teams.spec import parse_spec
from hub_teams.supervisor import TeamSupervisor
from tests.hub_teams.test_spec_charter import base

ROOT = Path(__file__).resolve().parents[2]
OWNERS = {"ulm-engineer-1": "ulm", "ulm-lead": "ulm"}


def P(pid, ppid, cmd, age=600.0, pgid=None):
    return guard.Proc(pid, ppid, pgid or pid, age, cmd)


def groups(**spans):
    """Groups remembered: pgid -> (agent, first, last)."""
    g = guard.Groups()
    g.g = {int(k[1:]): {"agent": a, "first": f, "last": la} for k, (a, f, la) in spans.items()}
    return g


NOW = 10_000.0


# ---------------------------------------------------------------- the finder: only provably the member's, only orphans
def test_only_an_old_orphan_proved_by_the_members_tag_or_group_is_found():
    procs = [
        P(
            10, 1, "/bin/zsh", pgid=50
        ),  # the stray busy loop: orphan in a remembered group of the member -> found (proof: group)
        P(11, 1, "/bin/zsh", age=20, pgid=50),  # too young: may be a daemon being handed over
        P(12, 500, "/bin/zsh", pgid=50),  # has a parent: its command is still running
        P(13, 1, "/bin/zsh", pgid=60),  # orphan, but its group is nobody's we know: not a member's
        P(14, 1, "/bin/zsh", pgid=70),  # orphan of a group of an agent this host does not run
        P(15, 1, "tmux new-session -d", pgid=50),  # tmux is never ours to reap
        P(16, 1, "/usr/local/bin/claude --resume x", pgid=50),  # nor a member's claude
        P(
            17, 1, "/usr/bin/python3 -m hub serve", pgid=90
        ),  # the hub: not in any member's group, no tag
        P(
            18, 1, "node vitest-worker", pgid=95
        ),  # a non-Apple binary: its environment proves it, whatever its group
    ]
    g = groups(
        g50=("ulm-engineer-1", NOW - 3000, NOW - 100), g70=("stranger", NOW - 3000, NOW - 100)
    )
    got = guard.find_orphans(procs, {18: "ulm-lead"}, OWNERS, g, NOW, me=999)
    assert [(o.pid, o.agent, o.team, o.proof) for o in got] == [
        (10, "ulm-engineer-1", "ulm", "group"),
        (18, "ulm-lead", "ulm", "env"),
    ]


def test_a_reused_process_group_is_not_the_members_a_process_started_after_the_span_is_left_alone():
    # the group 50 was seen until NOW-5000; a process of the same pgid that started at NOW-600 is some later, unrelated group
    g = groups(g50=("ulm-engineer-1", NOW - 9000, NOW - 5000))
    assert (
        guard.find_orphans([P(10, 1, "/bin/zsh", age=600, pgid=50)], {}, OWNERS, g, NOW, me=999)
        == []
    )
    # ... and one started inside the span (an hour before it ended) is the member's
    assert guard.find_orphans([P(10, 1, "/bin/zsh", age=5500, pgid=50)], {}, OWNERS, g, NOW, me=999)


def test_the_supervisors_own_pid_is_never_found():
    g = groups(g7=("ulm-lead", 0, NOW))
    assert (
        guard.find_orphans([P(7, 1, "python x", pgid=7)], {7: "ulm-lead"}, OWNERS, g, NOW, me=7)
        == []
    )


# ---------------------------------------------------------------- learning the groups of a member's descendants
def test_the_groups_of_everything_below_a_members_claude_are_remembered_and_nothing_else():
    procs = [
        P(100, 1, "/usr/local/bin/claude --resume x", pgid=100),
        P(101, 100, "/bin/zsh -c run", pgid=101),  # a Bash-tool shell (its own group)
        P(102, 101, "/bin/zsh", pgid=101),  # its subshell
        P(103, 101, "node vitest", pgid=103),
        P(
            200, 1, "/usr/local/bin/claude --resume y", pgid=200
        ),  # someone's own claude: no tag, not a member
        P(201, 200, "/bin/zsh -c other", pgid=201),
    ]
    r = guard.Reaper(lambda: procs, lambda: {100: "ulm-engineer-1"}, lambda *_: None)
    r.sweep(OWNERS, NOW)
    assert set(r.groups.g) == {100, 101, 103} and {v["agent"] for v in r.groups.g.values()} == {
        "ulm-engineer-1"
    }


# ---------------------------------------------------------------- the reaper: TERM, then KILL, logged, nothing on doubt
def reaper(procs, tags):
    sent, logs = [], []
    r = guard.Reaper(
        lambda: procs,
        lambda: tags,
        lambda pid, sig: sent.append((pid, sig)),
        lambda e, **kw: logs.append((e, kw)),
    )
    return r, sent, logs  # fmt: skip


def _scene(cmd="/bin/zsh -c while :; do :; done"):
    """A member's claude (100) whose shell (101, group 101) left an orphaned loop (110, same group)."""
    return [P(100, 1, "/usr/local/bin/claude --resume x", pgid=100), P(101, 100, "/bin/zsh -c run", pgid=101),
            P(110, 101, cmd, age=600, pgid=101)]  # fmt: skip


def test_term_first_then_kill_if_it_ignored_the_term_and_each_is_logged_with_member_and_command():
    procs = _scene()
    r, sent, logs = reaper(procs, {100: "ulm-engineer-1"})
    r.sweep(OWNERS, 0.0)  # the shell is alive: the group is learned, nothing is an orphan yet
    assert sent == []
    procs[:] = [
        procs[0],
        P(110, 1, "/bin/zsh -c while :; do :; done", age=100, pgid=101),
    ]  # its shell ended: the loop is an orphan
    r.sweep(OWNERS, 100.0)
    assert sent == [(110, signal.SIGTERM)]
    r.sweep(OWNERS, 105.0)  # too soon for a kill
    assert sent == [(110, signal.SIGTERM)]
    r.sweep(OWNERS, 111.0)
    assert sent == [(110, signal.SIGTERM), (110, signal.SIGKILL)]
    assert [e for e, _ in logs] == ["orphan_killed", "orphan_killed"]
    assert (
        logs[0][1]["member"] == "ulm-engineer-1"
        and logs[0][1]["team"] == "ulm"
        and logs[0][1]["proof"] == "group"
    )
    assert "while :" in logs[0][1]["command"] and logs[0][1]["signal"] == "TERM"


def test_a_pid_reused_by_another_command_is_a_new_case_not_a_kill():
    procs = _scene("/bin/zsh a")
    r, sent, _ = reaper(procs, {100: "ulm-lead"})
    r.sweep(OWNERS, 0.0)
    procs[:] = [procs[0], P(110, 1, "/bin/zsh a", age=100, pgid=101)]
    r.sweep(OWNERS, 100.0)
    procs[:] = [procs[0], P(110, 1, "/bin/zsh b", age=200, pgid=101)]
    r.sweep(OWNERS, 200.0)
    assert sent == [(110, signal.SIGTERM), (110, signal.SIGTERM)]


def test_the_remembered_groups_survive_a_restart_of_the_supervisor(tmp_path):
    f = tmp_path / "g.json"
    procs = _scene()
    r1 = guard.Reaper(lambda: procs, lambda: {100: "ulm-engineer-1"}, lambda *_: None, state=f)
    r1.sweep(OWNERS, 0.0)
    # restart: the shell and the claude's record are gone from the new process's memory, only the file is left
    procs[:] = [P(110, 1, "/bin/zsh -c loop", age=130, pgid=101)]
    sent = []
    r2 = guard.Reaper(lambda: procs, lambda: {}, lambda pid, sig: sent.append(pid), state=f)
    r2.sweep(OWNERS, 130.0)
    assert sent == [110]


@pytest.mark.parametrize("procs,tags,owners", [
    ([], {100: "ulm-lead"}, OWNERS),  # ps failed: knows nothing
    (_scene(), {100: "ulm-lead"}, {}),  # this host runs no team
])  # fmt: skip
def test_when_it_knows_nothing_it_does_nothing(procs, tags, owners):
    procs = (
        [procs[0], *[P(p.pid, 1, p.command, pgid=p.pgid) for p in procs[1:]]] if procs else procs
    )
    r, sent, _ = reaper(procs, tags)
    r.sweep(owners, 100.0)
    r.sweep(owners, 300.0)
    assert sent == []


# ---------------------------------------------------------------- real processes: the same proof against the real `ps`
FAKE_CLAUDE = """
import subprocess, sys, time
# like Claude Code's Bash tool: a shell in its OWN session; it starts a background job and the command ends
sh = "sleep {sec} >/dev/null 2>&1 & echo $! > {pidfile}; sleep 3"
subprocess.Popen(["bash", "-c", sh], start_new_session=True)
time.sleep(120)
"""


def _spawn_group(
    tmp: Path, name: str, sec: int, env: dict[str, str]
) -> tuple[subprocess.Popen, Path]:
    pidfile = tmp / f"{name}.pid"
    script = tmp / f"fake_claude_{name}.py"  # is_claude() takes this name
    script.write_text(FAKE_CLAUDE.format(sec=sec, pidfile=pidfile))
    return subprocess.Popen([sys.executable, str(script)], env={**os.environ, **env}), pidfile


def _read_pid(pidfile: Path) -> int:
    end = time.time() + 10
    while time.time() < end:
        if pidfile.exists() and pidfile.read_text().strip():
            return int(pidfile.read_text().strip())
        time.sleep(0.1)
    raise AssertionError("no pid")


def _alive(pid: int) -> bool:
    r = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    return bool(r.stdout.strip()) and not r.stdout.strip().startswith("Z")


def _wait_gone(pid: int, wait: float = 6.0) -> bool:
    end = time.time() + wait
    while time.time() < end:
        if not _alive(pid):
            return True
        time.sleep(0.1)
    return False


def test_a_real_orphan_left_by_a_members_shell_is_killed_and_the_others_survive_and_no_token_is_kept(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(guard, "ORPHAN_AGE_S", 0.0)
    secret = "tok-SECRET-1234567890"
    member, mine_f = _spawn_group(
        tmp_path, "m", 301, {"AGENT_TEAM_AGENT": "ulm-engineer-1", "HUB_TOKEN": secret}
    )
    stranger, theirs_f = _spawn_group(tmp_path, "s", 302, {})  # not a member: no tag
    other, others_f = _spawn_group(tmp_path, "o", 303, {"AGENT_TEAM_AGENT": "someone-else"})
    pids = []
    try:
        pids = [_read_pid(mine_f), _read_pid(theirs_f), _read_pid(others_f)]
        logs = []
        r = guard.Reaper(log=lambda e, **kw: logs.append((e, kw)), state=tmp_path / "groups.json")
        r.sweep(OWNERS, time.time())  # the shells are still running: the member's group is learned
        assert guard.read_tags().get(member.pid) == "ulm-engineer-1" and secret not in repr(
            guard.read_tags()
        )
        time.sleep(3.5)  # the commands end: the sleeps are orphans of init
        end = time.time() + 12
        while time.time() < end and _alive(pids[0]):
            r.sweep(OWNERS, time.time())
            time.sleep(1)
        assert _wait_gone(pids[0]), "the member's orphan is still running"
        assert _alive(pids[1]) and _alive(pids[2]), (
            "a process that is not provably a member's was touched"
        )
        assert secret not in repr(logs) and any(
            kw["pid"] == pids[0] and kw["proof"] == "group" for _, kw in logs
        )
    finally:
        for p in (member, stranger, other):
            p.kill()
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


# ---------------------------------------------------------------- the supervisor: owners come from its teams; it can be switched off
def test_the_supervisor_reaps_for_the_members_of_its_registered_teams(tmp_path, monkeypatch):
    spec = parse_spec(base(tmp_path), roots=(tmp_path,))
    reg = Registry(tmp_path / "state", roots=(tmp_path,))
    reg.save(spec, "running")
    sup = TeamSupervisor.__new__(TeamSupervisor)
    sup.reg, sup.clock = reg, lambda: 5.0
    seen = []
    sup.reaper = type("R", (), {"sweep": lambda self, owners, now: seen.append(owners) or []})()  # type: ignore[assignment]
    sup.sweep_orphans()
    assert set(seen[0]) == {m.agent_id for m in spec.members} and set(seen[0].values()) == {
        spec.slug
    }
    monkeypatch.setenv("HUB_GUARD_ORPHANS", "0")
    seen.clear()
    sup.sweep_orphans()
    assert seen == []


# ---------------------------------------------------------------- D: the core above team work
def test_a_members_claude_runs_niced_and_its_shell_carries_the_ownership_tag(tmp_path):
    spec = parse_spec(base(tmp_path), roots=(tmp_path,))
    for m in spec.members:
        sh = launcher.render_launch_sh(spec, m, "http://127.0.0.1:8700")
        assert f"exec nice -n {launcher.TEAM_NICE} " in sh and launcher.TEAM_NICE > 0
        assert f"AGENT_TEAM_AGENT={m.agent_id}" in sh and "export HUB_TOKEN" in sh


def _process_type(path: str) -> str:
    text = (ROOT / path).read_text()
    return (
        text.split("<key>ProcessType</key>")[1].split("<string>")[1].split("</string>")[0].strip()
    )


@pytest.mark.parametrize("path", [
    "integrations/launchd/prod/service.plist.tmpl",  # hub, brain-mcp, the indexer
    "integrations/launchd/com.agent-infra.hub-node.plist",
    "integrations/launchd/com.agent-infra.team-supervisor.plist",
])  # fmt: skip
def test_the_hub_brain_indexer_hub_node_and_supervisor_run_at_interactive_priority(path):
    assert _process_type(path) == "Interactive"
