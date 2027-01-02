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
def sweep_at(r, procs, t, cmd="/bin/zsh -c while :; do :; done", pid=110):
    """The loop was born at t=0 (the first sweep saw its shell): a real `ps` shows its age growing."""
    procs[:] = [procs[0], P(pid, 1, cmd, age=t, pgid=101)]
    return r.sweep(OWNERS, t)


HOT = {110: 1.0}  # the loop burns a core


def reaper(procs, tags, cpu=HOT, keep=()):
    sent, logs = [], []
    r = guard.Reaper(
        lambda: procs,
        lambda: tags,
        lambda pid, sig: sent.append((pid, sig)),
        lambda e, **kw: logs.append((e, kw)),
        cpu=lambda: cpu,
        keep=keep,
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
    sweep_at(
        r, procs, 100.0
    )  # its shell ended: the loop is an orphan burning CPU: the clock starts
    sweep_at(r, procs, 150.0)
    assert sent == []  # not yet 60 s of it
    sweep_at(r, procs, 161.0)
    assert sent == [(110, signal.SIGTERM)]
    sweep_at(r, procs, 165.0)  # too soon for a kill
    assert sent == [(110, signal.SIGTERM)]
    sweep_at(r, procs, 172.0)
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
    sweep_at(r, procs, 100.0, "/bin/zsh a")
    sweep_at(r, procs, 161.0, "/bin/zsh a")
    sweep_at(
        r, procs, 200.0, "/bin/zsh b"
    )  # another command now: the clock starts again, no KILL for the old one
    sweep_at(r, procs, 261.0, "/bin/zsh b")
    assert sent == [(110, signal.SIGTERM), (110, signal.SIGTERM)]


def test_the_remembered_groups_survive_a_restart_of_the_supervisor(tmp_path):
    f = tmp_path / "g.json"
    procs = _scene()
    r1 = guard.Reaper(
        lambda: procs, lambda: {100: "ulm-engineer-1"}, lambda *_: None, state=f, cpu=lambda: HOT
    )
    r1.sweep(OWNERS, 0.0)
    # restart: the shell and the claude's record are gone from the new process's memory, only the file is left
    sent = []
    r2 = guard.Reaper(
        lambda: procs, lambda: {}, lambda pid, sig: sent.append(pid), state=f, cpu=lambda: HOT
    )
    procs[:] = [P(110, 1, "/bin/zsh -c loop", age=130, pgid=101)]
    r2.sweep(OWNERS, 130.0)
    procs[:] = [P(110, 1, "/bin/zsh -c loop", age=200, pgid=101)]
    r2.sweep(OWNERS, 200.0)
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


# ---------------------------------------------------------------- what is NOT reaped: sanctioned long jobs and quiet orphans (eng1's review)
def _agent_job_tree(
    cmd_shell="/bin/zsh -c source snap; ( agent-job test -- scripts/local-stack/start.sh > log 2>&1 ) &",
):
    """The exact tree eng1 found live: a member's shell backgrounded an agent-job and exited; the shell and the job are ppid 1."""
    return [
        P(100, 1, "/usr/local/bin/claude --resume x", pgid=100),
        P(101, 100, "/bin/zsh -c run", pgid=101),
        P(33259, 101, cmd_shell, age=600, pgid=101),
        P(
            33260,
            33259,
            "/usr/bin/python3 /repo/.agent-team/bin/agent-job test -- start.sh",
            age=600,
            pgid=101,
        ),
        P(33261, 33260, "bash scripts/local-stack/start.sh", age=600, pgid=33261),
    ]


def _orphaned(t, tree):
    """The member's shell (101) exited: what it started is a child of init, born at t=0 (its age grows like a real ps)."""
    return [
        P(q.pid, 1 if q.ppid in (101, 1) else q.ppid, q.command, age=t, pgid=q.pgid)
        for q in tree
        if q.pid != 101 and q.pid != 100
    ]


def _run_tree(tree, cpu):
    r, sent, _ = reaper(tree, {100: "ulm-engineer-1"}, cpu=cpu)
    r.sweep(OWNERS, 0.0)  # the shell is alive: its group is learned
    base = list(tree)
    for t in (100.0, 200.0, 400.0, 1000.0):
        tree[:] = [base[0], *_orphaned(t, base)]
        r.sweep(OWNERS, t)
    return sent


def test_a_tree_with_an_agent_job_in_it_is_never_reaped_even_burning_cpu_and_orphaned():
    hot = {33259: 1.0, 33260: 1.0, 33261: 3.0}
    assert _run_tree(_agent_job_tree(), hot) == [], "a sanctioned agent-job run was killed"
    # the control: the SAME tree without agent-job in it is reaped, so the test above proves the exemption and not a blind spot
    plain = [
        P(q.pid, q.ppid, q.command.replace("agent-job", "runner"), age=q.age_s, pgid=q.pgid)
        for q in _agent_job_tree()
    ]
    assert {pid for pid, _ in _run_tree(plain, hot)} >= {33259}


def test_sanctioned_covers_the_whole_tree_its_group_and_its_parents_and_the_keep_list():
    procs = _agent_job_tree() + [
        P(500, 1, "/bin/zsh", pgid=500),
        P(501, 1, "node my-dev-server --watch", pgid=501),
    ]
    got = guard.sanctioned(procs, ("my-dev-server",))
    assert {101, 100, 33259, 33260, 33261, 501} <= got and 500 not in got


def test_an_orphan_that_does_not_burn_cpu_is_reported_once_and_never_killed():
    procs = _scene()
    r, sent, logs = reaper(procs, {100: "ulm-engineer-1"}, cpu={110: 0.0})
    r.sweep(OWNERS, 0.0)
    for t in (100.0, 300.0, 3000.0):
        sweep_at(r, procs, t, "/bin/zsh -c sleep 99999")
    assert sent == [] and [e for e, _ in logs] == ["orphan_seen"]


def test_a_burst_of_cpu_shorter_than_a_minute_does_not_start_a_kill():
    procs = _scene()
    cpu = {110: 1.0}
    r, sent, _ = reaper(procs, {100: "ulm-engineer-1"}, cpu=cpu)
    r.sweep(OWNERS, 0.0)
    sweep_at(r, procs, 100.0, "/bin/zsh -c build")
    cpu[110] = 0.0
    sweep_at(r, procs, 140.0, "/bin/zsh -c build")  # calm again: the clock is reset
    cpu[110] = 1.0
    sweep_at(r, procs, 150.0, "/bin/zsh -c build")
    sweep_at(r, procs, 200.0, "/bin/zsh -c build")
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


@pytest.mark.macos  # the proof is `ps -E` (another process's environment): Linux `ps` has no such flag, so no member is known there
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
        monkeypatch.setattr(guard, "HOT_FOR_S", 0.0)
        r = guard.Reaper(
            log=lambda e, **kw: logs.append((e, kw)),
            state=tmp_path / "groups.json",
            cpu=lambda: dict.fromkeys(pids, 1.0),
        )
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


@pytest.mark.guard
@pytest.mark.parametrize("path", [
    "integrations/launchd/prod/service.plist.tmpl",  # hub, brain-mcp, the indexer
    "integrations/launchd/com.agent-infra.hub-node.plist",
    "integrations/launchd/com.agent-infra.team-supervisor.plist",
])  # fmt: skip
def test_the_hub_brain_indexer_hub_node_and_supervisor_run_at_interactive_priority(path):
    assert _process_type(path) == "Interactive"


def test_the_hosts_own_daemons_that_a_member_started_are_never_reaped_even_burning_cpu():
    """Found live: colima's limactl (the Docker/Neo4j VM) is an old orphan tagged to the lead; a busy spell must not get it killed."""
    daemon = "/opt/homebrew/bin/limactl hostagent --pidfile /x/ha.pid"
    procs = [
        P(100, 1, "/usr/local/bin/claude --resume x", pgid=100),
        P(7455, 1, daemon, age=500000, pgid=7455),
    ]
    r, sent, _ = reaper(procs, {100: "ulm-engineer-1", 7455: "ulm-engineer-1"}, cpu={7455: 2.0})
    for t in (0.0, 100.0, 400.0, 4000.0):
        r.sweep(OWNERS, t)
    assert sent == []
    procs[1] = P(
        7456, 1, "/bin/zsh -c loop", age=500000, pgid=7456
    )  # control: an ordinary tagged orphan in the same state IS reaped
    r2, sent2, _ = reaper(procs, {100: "ulm-engineer-1", 7456: "ulm-engineer-1"}, cpu={7456: 2.0})
    for t in (0.0, 100.0, 400.0):
        r2.sweep(OWNERS, t)
    assert {pid for pid, _ in sent2} == {7456}
