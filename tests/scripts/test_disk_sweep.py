"""DISK-HYGIENE: the daily sweep removes only what is old, ours and unused, `ship` removes the shipped worktree only when
nothing is lost, and the supervisor says once when the disk is low."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from foundry.ship import worktrees
from hub_teams.supervisor import DISK_REPEAT_S, TeamSupervisor
from scripts import disk_sweep

ROOT = Path(__file__).resolve().parents[2]
DAY = 24 * 3600
LATER = 2  # days: ctime cannot be set, so a test moves the clock, not the files


def git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@x",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@x",
    }
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, env=env)  # fmt: skip
    return done.stdout.strip()


def make(path: Path, text: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


@pytest.fixture(autouse=True)
def _no_newest_runs_kept(monkeypatch):
    """The older tests are about the 24 h rule and git checkouts: let every pytest run be a candidate. The keep-newest-3 rule
    has its own test (DISK-LEAK)."""
    monkeypatch.setattr(disk_sweep, "KEEP_RUNS", 0)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    make(repo / ".gitignore", ".venv/\n.env\n__pycache__/\n.pytest_cache/\n")
    git(repo, "init", "-qb", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "first")
    return repo


def worktree(repo: Path, name: str, ahead: bool = False) -> Path:
    path = repo.parent / "repo-wt" / name
    git(repo, "worktree", "add", "-q", "-b", name, str(path))
    if ahead:
        make(path / name)
        git(path, "add", name)
        git(path, "commit", "-qm", name)
    return path


def swept(tmp: Path, repos: list[Path], run: bool, days: float = LATER, busy=lambda: set(), command=None, kill=None):  # fmt: skip
    lines: list[str] = []
    quiet = lambda args: subprocess.CompletedProcess(args, 1, "", "")  # noqa: E731  no colima, no processes
    disk_sweep.sweep(
        run, tmp, repos, say=lines.append, busy=busy, command=command or quiet,
        kill=kill or (lambda pid, sig: pytest.fail("killed")), now=time.time() + days * DAY,
    )  # fmt: skip
    return "\n".join(lines)


def temp_tree(tmp_path: Path) -> Path:
    tmp = tmp_path / "T"
    make(tmp / "eng1-rot-1" / "hub.db")
    make(tmp / "com.apple.thing" / "f")
    make(tmp / "pytest-of-me" / "pytest-1" / "f")
    make(tmp / "a-file")
    (tmp / "talagent").mkdir()
    (tmp / "link").symlink_to(make(tmp_path / "outside" / "keep").parent)
    return tmp


def test_old_temp_folders_go_and_everything_else_stays(tmp_path):
    tmp = temp_tree(tmp_path)
    said = swept(tmp, [], run=False)
    assert "would remove temp" in said and (tmp / "eng1-rot-1" / "hub.db").exists()  # dry run
    swept(tmp, [], run=True)
    assert not (tmp / "eng1-rot-1").exists() and not (tmp / "pytest-of-me" / "pytest-1").exists()
    assert (tmp / "pytest-of-me").is_dir() and (tmp / "com.apple.thing" / "f").exists()
    assert (tmp / "a-file").exists() and (tmp / "link").is_symlink() and (tmp / "talagent").is_dir()
    assert (tmp_path / "outside" / "keep").exists()


def test_a_temp_folder_that_is_new_used_not_ours_or_unknowable_stays(tmp_path):
    tmp = temp_tree(tmp_path)
    old = tmp / "eng1-rot-1"
    swept(tmp, [], run=True, days=0.5)  # touched within 24 h
    assert old.exists()
    swept(tmp, [], run=True, busy=lambda: {str((old / "hub.db").resolve())})
    assert old.exists() and not (tmp / "pytest-of-me" / "pytest-1").exists()
    assert disk_sweep.stale_temp(tmp, set(), time.time() + LATER * DAY, os.getuid() + 1) == []  # fmt: skip
    assert "no folder is touched" in swept(tmp, [], run=True, busy=lambda: None) and old.exists()


def test_a_file_just_changed_counts_even_with_an_old_mtime_inside_an_untouched_folder(tmp_path):
    inner = make(tmp_path / "d" / "kept-mtime")
    time.sleep(0.05)
    cutoff = time.time()
    time.sleep(0.05)
    assert disk_sweep.idle(inner.parent, cutoff) is not None  # nothing touched since
    os.utime(inner, (0, 0))  # as a copy that keeps old times: the folder itself stays as it was
    assert disk_sweep.idle(inner.parent, cutoff) is None


def test_the_real_lsof_sees_an_open_file(tmp_path):
    with make(tmp_path / "open").open() as held:
        busy = worktrees.busy_paths()
        assert busy is not None and worktrees.in_use(tmp_path, busy), held.name


def test_only_merged_clean_idle_task_worktrees_go(repo, tmp_path):
    done = worktree(repo, "done")
    make(done / "__pycache__" / "x.pyc")
    shared = make(tmp_path / "venv" / "marker").parent
    (done / ".venv").symlink_to(shared)
    ahead = worktree(repo, "ahead", ahead=True)
    dirty = worktree(repo, "dirty")
    make(dirty / "new")
    secret = worktree(repo, "secret")
    make(secret / ".env")
    lender = worktree(repo, "lender")
    make(lender / ".venv" / "bin")
    (worktree(repo, "borrower", ahead=True) / ".venv").symlink_to(lender / ".venv")
    locked = worktree(repo, "locked")
    git(repo, "worktree", "lock", str(locked))
    elsewhere = tmp_path / "deploy"
    git(repo, "worktree", "add", "-q", "--detach", str(elsewhere))

    swept(tmp_path / "none", [repo], run=True, days=0.5)  # worked in today
    assert done.exists()
    assert f"would remove worktree {done}" in swept(tmp_path / "none", [repo], run=False)
    assert done.exists()
    said = swept(tmp_path / "none", [repo], run=True)
    assert not done.exists() and (shared / "marker").exists(), said
    for kept in (ahead, dirty, secret, lender, locked, elsewhere):
        assert kept.exists(), kept.name
    assert "ignored file that is not a cache: .env" in said and "uses its .venv" in said


@pytest.mark.parametrize("name", ["eng1", "eng2", "eng3", "lead"])
def test_a_base_worktree_is_never_removed(name, repo, tmp_path):
    base = worktree(repo, name)
    said = swept(tmp_path / "none", [repo], run=True)
    assert base.exists() and "base worktree" in said


@pytest.mark.parametrize("how", ["untracked hidden by config", "assume-unchanged", "skip-worktree"])
def test_work_git_is_told_not_to_show_still_keeps_the_worktree(how, repo, tmp_path):
    wt = worktree(repo, "task")
    if how == "untracked hidden by config":
        git(repo, "config", "status.showUntrackedFiles", "no")
        make(wt / "unsaved")
    else:
        git(wt, "update-index", f"--{how}", ".gitignore")
        make(wt / ".gitignore", "changed, unseen")
    swept(tmp_path / "none", [repo], run=True)
    assert wt.exists()
    [found] = worktrees.listed(repo)
    assert worktrees.kept_because(found, [found], set())


def test_a_git_checkout_in_temp_is_left_to_the_worktree_rules(repo, tmp_path):
    tmp = tmp_path / "T"
    run_dir = tmp / "pytest-of-me" / "pytest-1"
    linked = tmp / "scratch" / "w"
    git(repo, "worktree", "add", "-q", "--detach", str(linked))
    make(linked / "unsaved")
    inside_run = run_dir.parent / "pytest-2" / "w"
    git(repo, "worktree", "add", "-q", "--detach", str(inside_run))
    clone = tmp / "tmpclone"
    git(repo.parent, "clone", "-q", str(repo), str(clone))
    # a run's own throwaway repository and worktree go with the run
    own = run_dir / "own"
    own.parent.mkdir(parents=True)
    git(repo.parent, "init", "-qb", "main", str(own))
    make(own / "f")
    git(own, "add", "-A")
    git(own, "commit", "-qm", "one")
    git(own, "worktree", "add", "-q", "--detach", str(run_dir / "own-wt"))
    swept(tmp, [], run=True)
    assert (linked / "unsaved").exists() and inside_run.exists() and clone.exists()
    assert not run_dir.exists()


def test_a_worktree_a_process_stands_in_stays(repo, tmp_path):
    done = worktree(repo, "done")
    swept(tmp_path / "none", [repo], run=True, busy=lambda: {str(done.resolve())})
    assert done.exists()


@pytest.mark.parametrize("state", ["rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG"])  # fmt: skip
def test_a_worktree_in_the_middle_of_git_work_stays(repo, tmp_path, state):
    done = worktree(repo, "done")
    (Path(git(done, "rev-parse", "--absolute-git-dir")) / state).write_text("x")
    said = swept(tmp_path / "none", [repo], run=True)
    assert done.is_dir() and "in the middle" in said


def test_a_remove_git_refuses_puts_the_venv_link_back(repo, tmp_path, monkeypatch):
    wt = worktree(repo, "done")
    (wt / ".venv").symlink_to(tmp_path)
    make(wt / "late")  # appeared after the check: git itself refuses (no --force)
    [found] = worktrees.listed(repo)
    assert worktrees.remove(repo, found) and (wt / "late").exists()
    assert (wt / ".venv").is_symlink()


def test_only_an_old_process_really_running_fake_claude_is_ended(tmp_path):
    me = os.getuid()
    ps = "\n".join(
        [
            f"{me} 11 07:00:00 /v/bin/python /w/tests/hub_teams/fake_claude.py --model x",
            f"{me} 12 05:00:00 /v/bin/python /w/tests/hub_teams/fake_claude.py",  # too young
            f"{me} 13 2-00:00:00 /Frameworks/Python /w/fake_claude.py",
            f"{me} 14 07:00:00 grep fake_claude.py x",
            f"{me} 15 07:00:00 /v/bin/python -m pytest tests/hub_teams/fake_claude.py",
            f"{me + 1} 16 07:00:00 /v/bin/python /w/fake_claude.py",
        ]
    )
    assert disk_sweep.old_fakes(ps, me) == [11, 13]
    ended: list[int] = []

    def command(args: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 0 if args[0] == "ps" else 1, ps, "")

    assert "would end old test process 11" in swept(tmp_path, [], run=False, command=command)
    swept(tmp_path, [], run=True, command=command, kill=lambda pid, sig: ended.append(pid))
    assert ended == [11, 13]


def test_colima_is_trimmed_only_when_it_runs_and_only_for_real(tmp_path):
    ran: list[list[str]] = []

    def command(args: list[str]) -> subprocess.CompletedProcess[str]:
        ran.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    assert "would run: colima ssh" in swept(tmp_path, [], run=False, command=command)
    assert not any("fstrim" in a for a in ran)
    swept(tmp_path, [], run=True, command=command)
    assert ["colima", "ssh", "--", "sudo", "fstrim", "/var/lib/docker"] in ran


def test_low_disk_is_said_once_with_its_cause_again_after_a_day_and_when_it_gets_worse(tmp_path):
    sent: list[tuple[str, str]] = []
    down = [False]

    def send_dm(to: str, text: str, data: dict) -> None:
        if down[0]:
            raise OSError("hub down")
        sent.append((to, text))

    sup = SimpleNamespace(
        reg=SimpleNamespace(base=tmp_path), host="mini", api=SimpleNamespace(send_dm=send_dm), log=lambda *a, **k: None
    )  # fmt: skip

    def check(now: float, gib: float) -> int:
        TeamSupervisor.check_disk(sup, now, lambda: int(gib * 2**30), lambda: "Build leftovers: temp files 12.0 GiB")  # type: ignore[arg-type]  # fmt: skip
        return len(sent)

    assert check(1e9, 21) == 0
    down[0] = True
    with pytest.raises(OSError):
        check(1e9, 3.3)
    down[0] = False
    assert check(1e9 + 1, 3.3) == 1  # not marked as said while the send failed
    assert sent[0] == ("ayman", "Disk low on mini: 3.3 GiB free. Build leftovers: temp files 12.0 GiB.")  # fmt: skip
    assert check(1e9 + 600, 3) == 1 and check(1e9 + 700, 22) == 1 and check(1e9 + 800, 3) == 1
    assert check(1e9 + 1 + DISK_REPEAT_S, 3) == 2
    day = 1e9 + 1 + DISK_REPEAT_S
    assert check(day + 1, 30) == 2 and check(day + 2, 3) == 2  # back within six hours: known to him
    assert check(day + 3, 30) == 2 and check(day + 6 * 3600, 19) == 3  # low again, hours later
    assert (
        check(day + 6 * 3600 + 1, 9) == 4 and check(day + 6 * 3600 + 2, 11) == 4
    )  # worse, at once
    assert check(day + 6 * 3600 + 3, 9) == 4 and check(day + 6 * 3600 + 4, 4) == 5


def test_when_builds_are_held_for_space_each_team_s_lead_is_told_what_may_go_and_nothing_is_cleared(
    tmp_path,
):
    sent: list[tuple[str, str]] = []
    away = [True]

    def dm(to: str, text: str, data: dict) -> None:
        if away[0] or (to == "blue-lead-1" and len(sent) < 3):
            raise ConnectionError("cut off half way")
        sent.append((to, text))

    teams = {"blue": ("blue-lead-1", "running"), "red": ("red-lead-1", "stopped"), "one": ("lead", "running")}  # fmt: skip
    reg = SimpleNamespace(base=tmp_path, slugs=lambda: list(teams),
                          load=lambda t: (SimpleNamespace(lead=SimpleNamespace(agent_id=teams[t][0])), teams[t][1]))  # fmt: skip
    sup = SimpleNamespace(reg=reg, host="mini", log=lambda *a, **k: None,
                          api=SimpleNamespace(send_dm=dm))  # fmt: skip

    def check(now: float, gb: float) -> int:
        TeamSupervisor.check_build_room(sup, now, lambda: int(gb * 1e9))  # type: ignore[arg-type]
        return len(sent)

    assert check(1e9, 15.1) == 0
    (tmp_path / "clean-report.json").write_text(json.dumps({"docker_listed_only": {"docker_by_its_count": ["Images\t50GB\t25GB", "Build Cache\t20.96GB\t13.55GB"]}}))  # fmt: skip
    assert (
        check(1e9 - 60, 14.2) == 0
    )  # the hub is away: nobody heard it, and it is not marked as said
    away[0] = False
    assert (
        check(1e9, 14.2) == 2
    )  # one could not be reached: the others are told, and not a second time
    assert sorted(to for to, _ in sent) == ["agent-hub-2-lead-1", "lead"]
    text = sent[0][1]
    assert "14.2 GB free" in text and "`docker builder prune --filter until=48h`" in text and "13.55GB" in text  # fmt: skip
    assert "Never an image or a volume" in text
    assert "under 12 tests and builds wait" in text
    sent.append(("-", "-"))
    assert check(1e9 + 600, 12) == 3 and check(1e9 + DISK_REPEAT_S, 12) == 6  # once a day


def test_the_installer_changes_nothing_by_default_and_the_job_runs_for_real(tmp_path):
    script = ROOT / "integrations" / "launchd" / "install-disk-sweep.sh"
    env = {**os.environ, "AGENTS_DIR": str(tmp_path), "LAUNCHCTL": "false"}
    done = subprocess.run([str(script)], capture_output=True, text=True, env=env, check=True)
    assert "nothing was changed" in done.stdout and list(tmp_path.iterdir()) == []
    plist = (ROOT / "integrations" / "launchd" / "com.agent-infra.disk-sweep.plist").read_text()
    assert "<string>scripts/disk_sweep.py</string>\n    <string>--run</string>" in plist


def test_the_command_is_a_dry_run_by_default(monkeypatch, capsys):
    seen: list[bool] = []
    monkeypatch.setattr(disk_sweep, "sweep", lambda run, *a, **k: seen.append(run))
    assert disk_sweep.main([]) == 0 and disk_sweep.main(["--run"]) == 0
    assert seen == [False, True] and "nothing is changed" in capsys.readouterr().out


def age(path: Path, hours: float) -> None:
    """Make a folder and what is in it look `hours` old (its ctime cannot be set, so the test moves the clock instead)."""
    t = time.time() - hours * 3600
    for p in [path, *path.rglob("*")]:
        os.utime(p, (t, t))


def test_edge_and_pytest_leftovers_go_after_an_hour_and_the_newest_runs_stay(tmp_path, monkeypatch):
    monkeypatch.setattr(disk_sweep, "KEEP_RUNS", 3)
    tmp = tmp_path / "T"
    edge_old = make(tmp / "com.microsoft.edgemac.msedge_url_fetcher_1" / "unpacked").parent
    other = make(tmp / "eng1-rot-1" / "hub.db").parent  # not a leak: the 24 h rule
    runs = [make(tmp / "pytest-of-me" / f"pytest-{n}" / "f").parent for n in range(1, 6)]
    for n, run in enumerate(
        runs
    ):  # pytest-1 oldest ... pytest-5 newest, all but the last long idle
        age(run, 10 - n)
    age(edge_old, 5)
    age(other, 5)
    # the clock is 2 h on, so everything is past the hour
    later = time.time() + 2 * 3600
    lines: list[str] = []
    quiet = lambda args: subprocess.CompletedProcess(args, 1, "", "")  # noqa: E731
    disk_sweep.sweep(True, tmp, [], say=lines.append, busy=lambda: set(), command=quiet, now=later, full=False)  # fmt: skip
    assert not edge_old.exists()
    assert other.exists()  # a leaks run never touches the 24 h kind
    kept = sorted(r.name for r in runs if r.exists())
    assert kept == ["pytest-3", "pytest-4", "pytest-5"]  # the newest 3 stay, the two older go
    assert (tmp / "pytest-of-me").is_dir()


def test_a_leak_touched_within_the_hour_stays(tmp_path, monkeypatch):
    monkeypatch.setattr(disk_sweep, "KEEP_RUNS", 0)
    tmp = tmp_path / "T"
    fresh = make(tmp / "com.microsoft.edgemac.msedge_url_fetcher_9" / "u").parent
    run = make(tmp / "pytest-of-me" / "pytest-1" / "f").parent
    lines: list[str] = []
    quiet = lambda args: subprocess.CompletedProcess(args, 1, "", "")  # noqa: E731
    disk_sweep.sweep(True, tmp, [], say=lines.append, busy=lambda: set(), command=quiet, now=time.time() + 1800, full=False)  # fmt: skip
    assert fresh.exists() and run.exists()
    disk_sweep.sweep(True, tmp, [], say=lines.append, busy=lambda: set(), command=quiet, now=time.time() + 2 * 3600, full=False)  # fmt: skip
    assert not fresh.exists() and not run.exists()


def test_a_leaks_run_skips_worktrees_colima_and_test_processes(repo, tmp_path):
    done = worktree(repo, "done")
    calls: list[list[str]] = []

    def command(args):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    disk_sweep.sweep(True, tmp_path / "none", [repo], say=lambda _: None, busy=lambda: set(), command=command, now=time.time() + 3 * DAY, full=False)  # fmt: skip
    assert done.exists() and calls == []


def test_the_30_minute_pass_trims_colima_when_the_disk_is_low_and_at_most_once_an_hour(tmp_path):
    ran, said, gib = [], [], 2**30

    def command(args):
        ran.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    def leaks(free, minutes, run=True):
        ran.clear()
        disk_sweep.sweep(
            run, None, [], say=said.append, busy=lambda: set(), command=command, now=1e9 + minutes * 60, full=False,
            free=lambda: int(free * gib), trim_file=tmp_path / "state" / "disk_trim",
        )  # fmt: skip
        return disk_sweep.TRIM in ran

    assert not leaks(25, 0)  # room enough
    assert (
        not leaks(24, 0, run=False) and "would run" in said[-1]
    )  # a dry run trims and notes nothing
    assert leaks(24, 0)
    assert not leaks(3, 30)  # however low: tried within the hour
    assert leaks(3, 60)
    assert leaks(3, 30)  # a clock put back does not hold it for good
    (tmp_path / "state" / "disk_trim").unlink()
    (tmp_path / "state").rmdir()
    (tmp_path / "state").write_text("a file in the way")
    assert not leaks(3, 200) and "could not note" in said[-1]


@pytest.mark.guard
def test_the_leaks_plist_is_a_valid_30_minute_job():
    import plistlib

    p = plistlib.loads(
        (ROOT / "integrations/launchd/com.agent-infra.disk-sweep-leaks.plist").read_bytes()
    )
    assert p["StartInterval"] == 1800 and p["ProgramArguments"][-2:] == ["--run", "--leaks"]
    assert p["Label"] == "com.agent-infra.disk-sweep-leaks"


# ------------------------------------------------------------------------------------------------ SCRATCH-SWEEP
NOW = time.time()
HOUR = 3600


@pytest.fixture
def aged(monkeypatch):
    """age(path, seconds): pretend this file/folder last changed that long before NOW (ctime cannot be set; reads never change it)."""
    table: dict[int, float] = {}
    monkeypatch.setattr(
        disk_sweep, "_changed", lambda st: table.get(st.st_ino, max(st.st_mtime, st.st_ctime))
    )

    def age(path: Path, seconds: float) -> None:
        for p in [path, *(path.rglob("*") if path.is_dir() and not path.is_symlink() else [])]:
            table[p.lstat().st_ino] = NOW - seconds

    return age


def scratch_root(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "claude-501"
    sp = root / "-Users-x-dev-proj" / "sess-1" / "scratchpad"
    sp.mkdir(parents=True)
    return root, sp


def sized(path: Path, kib: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * kib * 1024)
    return path


def tidy(root, run, busy=None, over_file=None, home=None, now=None):
    lines: list[str] = []
    over = disk_sweep.sweep_scratchpads(
        root, busy or set(), NOW if now is None else now, os.getuid(), run, lines.append, over_file, claude_home=home or root.parent / "no-claude"
    )  # fmt: skip
    return over, "\n".join(lines)


def test_a_live_pad_keeps_its_node_modules_and_any_tree_with_a_fresh_file_whole(tmp_path, aged):
    root, sp = scratch_root(tmp_path)
    nm = [sized(sp / "app" / "node_modules" / "dep" / f"f{n}.js", 4) for n in range(3)]
    aged(
        sp / "app", 2 * HOUR
    )  # a build output two hours old: reading it never touched its mtime, the app is in use
    tree = [sized(sp / "report" / f"part{n}.txt", 4) for n in range(3)]
    aged(sp / "report", 5 * 86400)
    fresh = sized(sp / "report" / "today.txt", 4)  # one fresh file keeps the whole tree
    aged(fresh, 10)
    tidy(root, run=True)
    assert all(f.exists() for f in [*nm, *tree, fresh])


def test_an_old_tree_goes_whole_and_a_dry_run_changes_nothing(tmp_path, aged):
    root, sp = scratch_root(tmp_path)
    old = [sized(sp / "old-tree" / "a" / f"f{n}.bin", 4) for n in range(3)]
    aged(sp / "old-tree", 4 * 86400)
    newer = sized(sp / "newer.txt", 4)
    aged(newer, 2 * 86400)  # not old enough
    _, said = tidy(root, run=False)
    assert "would remove" in said and all(f.exists() for f in old)
    _, said = tidy(root, run=True)
    assert (
        not (sp / "old-tree").exists()
        and newer.exists()
        and "older than 3 days" in said
        and sp.is_dir()
    )


def test_a_file_open_in_a_process_keeps_its_whole_tree_however_old(tmp_path, aged):
    root, sp = scratch_root(tmp_path)
    held = sized(sp / "profile" / "Default" / "cache.bin", 4)
    other = sized(sp / "profile" / "Default" / "other.bin", 4)
    aged(sp / "profile", 9 * 86400)
    tidy(root, run=True, busy={str(held)})
    assert held.exists() and other.exists()
    tidy(root, run=True)
    assert not (sp / "profile").exists()


def ended_session(tmp_path, root, aged, transcript_hours):
    """A session that has ended: transcript idle for `transcript_hours`, the pad's files 2 days old (too young for the age rule)."""
    home = tmp_path / "claude-home"
    transcript = home / "projects" / "-Users-x-dev-proj" / "sess-1.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text("{}")
    os.utime(transcript, (NOW - transcript_hours * HOUR, NOW - transcript_hours * HOUR))
    return home


def test_build_output_goes_whole_only_when_the_session_has_ended(tmp_path, aged):
    root, sp = scratch_root(tmp_path)
    nm = [sized(sp / "app" / "node_modules" / "dep" / f"f{n}.js", 4) for n in range(2)]
    src = sized(sp / "app" / "src" / "main.js", 4)
    aged(sp / "app", 2 * 86400)
    # transcript touched 3 h ago: the session is alive
    home = ended_session(tmp_path, root, aged, 3)
    tidy(root, run=True, home=home)
    assert all(f.exists() for f in nm) and src.exists()
    # a process has something of the pad open: alive, however old the transcript
    os.utime(
        home / "projects" / "-Users-x-dev-proj" / "sess-1.jsonl", (NOW - 30 * HOUR, NOW - 30 * HOUR)
    )
    elsewhere = sized(sp / "other.log", 4)
    aged(elsewhere, 2 * 86400)
    tidy(
        root, run=True, home=home, busy={str(elsewhere)}
    )  # a process holds another entry of the pad: the session is alive
    assert all(f.exists() for f in nm)
    # ended: no process in the pad and transcript idle for over a day: the build folder goes, as a whole, and nothing else
    tidy(root, run=True, home=home)
    assert not (sp / "app" / "node_modules").exists() and src.exists()


def test_over_the_cap_whole_entries_go_oldest_first_and_what_cannot_go_is_reported(
    tmp_path, aged, monkeypatch
):
    root, sp = scratch_root(tmp_path)
    entries = []
    for n in range(4):
        entries.append(sized(sp / f"e{n}" / "data.bin", 16))
        aged(sp / f"e{n}", (10 - n) * HOUR)  # e0 is the oldest
    # room for three and a half of the four: one must go (a folder itself takes 4 KiB on ext4 and nothing on APFS)
    one = sum(p.lstat().st_blocks * 512 for p in (sp / "e0", entries[0]))
    monkeypatch.setattr(disk_sweep, "SCRATCH_CAP", one * 7 // 2)
    tidy(root, run=True)
    assert [e.exists() for e in entries] == [False, True, True, True]
    assert not (sp / "e0").exists()  # the whole entry, not just its file
    # only open or fresh data above the cap: reported in memory and for the supervisor
    monkeypatch.setattr(disk_sweep, "SCRATCH_CAP", 8 * 1024)
    over_file = tmp_path / "state" / "scratch_over.json"
    over, said = tidy(root, run=True, busy={str(e) for e in entries}, over_file=over_file)
    assert str(sp) in over and "over the" in said
    assert json.loads(over_file.read_text())["over"][str(sp)]["bytes"] > 8 * 1024
    tidy(root, run=True, over_file=over_file)  # nothing is open any more
    assert not over_file.exists()


def test_a_link_is_removed_as_a_link_and_a_linked_scratchpad_is_ignored(tmp_path, aged):
    root, sp = scratch_root(tmp_path)
    outside = sized(tmp_path / "outside" / "keep.txt", 4)
    (sp / "link").symlink_to(outside)
    (sp / "dirlink").symlink_to(outside.parent)
    aged(sp / "link", 5 * 86400)
    aged(sp / "dirlink", 5 * 86400)
    other = root / "-Users-y-dev-other" / "sess-2"
    other.mkdir(parents=True)
    (other / "scratchpad").symlink_to(outside.parent)
    tidy(root, run=True)
    assert outside.exists() and not (sp / "link").is_symlink() and not (sp / "dirlink").is_symlink()
    assert (other / "scratchpad").is_symlink() and disk_sweep.scratchpads(root, os.getuid()) == [sp]


def test_when_nothing_can_be_known_about_open_files_no_scratchpad_is_touched(tmp_path):
    root, sp = scratch_root(tmp_path)
    old = sized(sp / "old.txt", 4)
    lines: list[str] = []
    quiet = lambda args: subprocess.CompletedProcess(args, 1, "", "")  # noqa: E731
    disk_sweep.sweep(True, tmp_path / "T", [], say=lines.append, busy=lambda: None, command=quiet, now=time.time() + 9 * DAY, scratch_root=root)  # fmt: skip
    assert old.exists() and "no folder is touched" in "\n".join(lines)
    disk_sweep.sweep(True, tmp_path / "T", [], say=lines.append, busy=lambda: set(), command=quiet, now=time.time() + 9 * DAY, scratch_root=root)  # fmt: skip
    assert not old.exists()


def test_the_supervisor_tells_ayman_once_a_day_while_a_scratchpad_stays_over_its_cap(tmp_path):
    sent: list[tuple[str, str]] = []
    sup = SimpleNamespace(
        reg=SimpleNamespace(base=tmp_path), host="mini",
        api=SimpleNamespace(send_dm=lambda to, text, data: sent.append((to, text))), log=lambda *a, **k: None,
    )  # fmt: skip
    over_file = tmp_path / "scratch_over.json"

    def check(now: float) -> int:
        TeamSupervisor.check_scratch(sup, now)  # type: ignore[arg-type]
        return len(sent)

    assert check(1e9) == 0  # no file: all within the cap
    over_file.write_text(json.dumps({"at": 1e9, "over": {"/private/tmp/claude-501/-Users-x-dev-proj/abcdef12-aaaa/scratchpad": {"bytes": 3.5 * 2**30, "cap": 2 * 2**30}}}))  # fmt: skip
    assert (
        check(1e9 + 1) == 1
        and "3.5 GiB" in sent[0][1]
        and "2 GiB cap" in sent[0][1]
        and "mini" in sent[0][1]
    )
    assert check(1e9 + 600) == 1  # not again within the day
    assert check(1e9 + 2 + DISK_REPEAT_S) == 2
    over_file.unlink()
    check(1e9 + 3 + DISK_REPEAT_S)
    over_file.write_text(
        json.dumps({"at": 1, "over": {"/p/s/scratchpad": {"bytes": 3 * 2**30, "cap": 2 * 2**30}}})
    )
    assert check(1e9 + 4 + DISK_REPEAT_S) == 3  # another scratchpad: at once


# ------------------------------------------------------------------------- what a process names by another path of the same folder
def test_a_path_counts_in_both_its_spellings(tmp_path):
    real = make(tmp_path / "real" / "f")
    (tmp_path / "link").symlink_to(real.parent)
    got = worktrees.both_spellings({"/var/x/sock", "/private/tmp/y", str(tmp_path / "link" / "f")})
    assert {"/var/x/sock", os.path.realpath("/var/x/sock"), "/private/tmp/y", "/tmp/y"} <= got
    assert str(real.resolve()) in got


def other_name(tmp_path: Path) -> tuple[Path, Path]:
    """A folder, and a link that leads to it: as /private/var and /var."""
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    return tmp_path / "real", tmp_path / "link"


def test_every_pass_knows_a_folder_in_use_by_its_other_name(tmp_path, repo):
    real, link = other_name(tmp_path)
    names = ("com.microsoft.edgemac.X", "pytest-of-me/pytest-1", "old-build")
    for name in names:
        make(real / name / "f")
    root = real / "claude-501"
    pad = make(root / "-proj" / "sess" / "scratchpad" / "held" / "f").parent
    done = worktree(repo, "done")
    (tmp_path / "wt-link").symlink_to(done.parent)
    held = {f"{link}/{name}/f" for name in names} | {
        f"{link}/claude-501/-proj/sess/scratchpad/held/f",
        f"{tmp_path}/wt-link/done/f",
    }

    def run(busy: set[str]) -> None:
        quiet = lambda args: subprocess.CompletedProcess(args, 1, "", "")  # noqa: E731
        disk_sweep.sweep(True, real, [repo], say=lambda _: None, busy=lambda: busy, command=quiet, now=time.time() + 9 * DAY, scratch_root=root)  # fmt: skip

    run(held)
    assert all((real / n / "f").exists() for n in names) and pad.exists() and done.exists()
    run(set())
    assert not any((real / n).exists() for n in names) and not pad.exists() and not done.exists()


def test_the_lock_folder_of_a_running_browser_stays(tmp_path):
    """Chromium's SingletonSocket, asked of the real lsof: it names the socket by the path it was bound with."""
    with tempfile.TemporaryDirectory(
        dir="/tmp", prefix="sw-"
    ) as short:  # a socket's path may be 104 characters long
        real, link = other_name(Path(short).resolve())
        lock = real / "com.microsoft.edgemac.Y"
        lock.mkdir()
        with socket.socket(socket.AF_UNIX) as s:
            s.bind(str(link / lock.name / "SingletonSocket"))
            s.listen()
            busy = worktrees.busy_paths()
            assert (
                busy and str(lock / "SingletonSocket") in busy
            )  # `ship` and the resource manager ask it too
            swept(real, [], run=True, busy=worktrees.busy_paths)
            assert lock.exists()
        swept(real, [], run=True, busy=worktrees.busy_paths)
        assert not lock.exists()


def test_the_word_linux_lsof_writes_behind_a_socket_is_not_part_of_its_path(monkeypatch):
    """Lines as lsof prints them on Linux (`-Ft`: what the entry is, `-Fn`: its name), read on any machine."""
    said = [
        "p7", "f3", "tunix", "n/s/lock/SingletonSocket type=STREAM",
        "f4", "tunix", "n/s/listens type=STREAM (LISTEN)",
        "f5", "tunix", "n/s/odd type=STREAM type=SEQPACKET",  # a socket that is really called so: one ending goes
        "f6", "tunix", "ntype=STREAM",  # one without a path
        "f7", "tREG", "n/s/file type=STREAM",  # a file that is really called so
        "f8", "tunix", "n/s/notes type=of thing",
        "f9", "n/s/unsaid type=STREAM",  # lsof does not say what it is: as it stands
    ]  # fmt: skip
    monkeypatch.setattr(
        worktrees.subprocess,
        "run",
        lambda args, **kw: subprocess.CompletedProcess(args, 0, "\n".join(said) + "\n", ""),
    )
    busy = worktrees.busy_paths()
    assert busy and {"/s/lock/SingletonSocket", "/s/listens", "/s/odd type=STREAM"} <= busy
    assert {"/s/file type=STREAM", "/s/notes type=of thing", "/s/unsaid type=STREAM"} <= busy
    assert not {"/s/file", "/s/odd", "/s/notes", "/s/unsaid"} & busy


# ------------------------------------------------------------------------------------------------ git work in a scratch folder
def cloned(repo: Path, to: Path) -> Path:
    """A clean copy of a repository that lies outside the scratch folders."""
    to.parent.mkdir(parents=True, exist_ok=True)
    git(repo.parent, "clone", "-q", str(repo), str(to))
    return to


def commit(where: Path, name: str) -> None:
    make(where / name)
    git(where, "add", name)
    git(where, "commit", "-qm", name)


def unsaved_work(how: str, repo: Path, sp: Path) -> Path:
    """An entry of the pad with work that is nowhere else; returns the entry."""
    c = sp / "entry"
    if how == "a worktree with a commit no branch has":
        git(repo, "worktree", "add", "-q", "--detach", str(c))
        commit(c, "late")
        return c
    if how == "a locked worktree":
        git(repo, "worktree", "add", "-q", "-b", "task", str(c))
        git(repo, "worktree", "lock", str(c))
        return c
    if how == "a changed worktree deep inside":
        git(repo, "worktree", "add", "-q", "-b", "task", str(c / "deep" / "er"))
        make(c / "deep" / "er" / "new")
        return c
    if how == "no remote at all":
        git(sp, "init", "-qb", "main", str(c))
        commit(c, "one")
        return c
    if how == "its only other copy lies in the scratch folder too":
        git(sp, "init", "-qb", "main", str(sp / "origin"))
        commit(sp / "origin", "one")
        return cloned(sp / "origin", c)
    if how == "a bare copy":
        git(repo.parent, "clone", "-q", "--bare", str(repo), str(c / "x.git"))
        cloned(c / "x.git", sp / "w")
        commit(sp / "w", "two")
        git(sp / "w", "push", "-q", "origin", "main")
        shutil.rmtree(sp / "w")
        return c
    inner = cloned(repo, c / "deep" / "er" if how == "deep inside" else c)
    make(inner / ".venv" / "f")  # ignored, and a build folder: it stays with the rest
    if how in ("changed", "deep inside"):
        make(inner / ".gitignore", "changed")
    elif how == "untracked":
        make(inner / "new")
    elif how == "untracked, and git is told to hide it":
        make(inner / "new")
        git(inner, "config", "status.showUntrackedFiles", "no")
    elif how == "ignored, and no cache":
        make(inner / ".env")
    elif how == "stashed":
        make(inner / ".gitignore", "changed")
        git(inner, "stash", "-q")
    elif how == "a commit":
        commit(inner, "mine")
    elif how == "a commit on another branch":
        git(inner, "switch", "-qc", "side")
        commit(inner, "mine")
        git(inner, "switch", "-q", "main")
    elif how == "a commit no branch has":
        git(inner, "switch", "-q", "--detach")
        commit(inner, "mine")
    elif how == "a rebase half done":
        (inner / ".git" / "rebase-merge").mkdir()
    elif how == "a worktree of it is elsewhere":
        git(inner, "worktree", "add", "-q", "--detach", str(sp.parents[3] / "outside-wt"))
    elif how == "git cannot read it":
        (inner / ".git" / "HEAD").write_text("nonsense")
    return c


UNSAVED = (
    "changed", "deep inside", "untracked", "untracked, and git is told to hide it", "ignored, and no cache", "stashed",
    "a commit", "a commit on another branch", "a commit no branch has", "no remote at all", "a rebase half done",
    "its only other copy lies in the scratch folder too", "a bare copy", "a worktree with a commit no branch has",
    "a locked worktree", "a changed worktree deep inside", "a worktree of it is elsewhere", "git cannot read it",
)  # fmt: skip


@pytest.mark.parametrize("how", UNSAVED)
def test_git_work_that_is_nowhere_else_stays_in_a_scratch_folder(how, repo, tmp_path, aged, monkeypatch):  # fmt: skip
    root, sp = scratch_root(tmp_path)
    entry = unsaved_work(how, repo, sp)
    before = sorted(str(p) for p in entry.rglob("*") if "/.git/" not in str(p))
    aged(sp, 9 * 86400)
    _, said = tidy(root, run=True)  # old
    monkeypatch.setattr(disk_sweep, "SCRATCH_CAP", 1)
    aged(sp, 2 * 86400)
    _, more = tidy(root, run=True)  # over the cap, and its session has ended
    assert sorted(str(p) for p in entry.rglob("*") if "/.git/" not in str(p)) == before, said + more
    for lines in (said, more):
        assert f"scratch {entry}: kept, " in lines and f"scratch {entry}: removed" not in lines


def test_a_copy_with_nothing_of_its_own_goes_and_every_entry_is_named(repo, tmp_path, aged):
    root, sp = scratch_root(tmp_path)
    copy = cloned(repo, sp / "copy")
    make(copy / "__pycache__" / "x.pyc")
    pushed = cloned(repo, sp / "pushed")
    git(pushed, "switch", "-qc", "side")
    commit(pushed, "mine")
    git(pushed, "push", "-q", "origin", "side")
    linked = sp / "linked"
    git(repo, "worktree", "add", "-q", "--detach", str(linked))
    far = cloned(repo, sp / "far")
    git(far, "remote", "set-url", "origin", "https://example.com/x.git")  # as last seen: no network
    plain = make(sp / "notes.txt")
    gone = (copy, pushed, linked, far, plain)
    aged(sp, 9 * 86400)
    _, said = tidy(root, run=False)
    assert all(p.exists() for p in gone)
    assert all(f"scratch {p}: would remove (" in said for p in gone), said
    _, said = tidy(root, run=True)
    assert not any(p.exists() for p in gone), said
    assert all(f"scratch {p}: removed (" in said for p in gone) and (repo / ".gitignore").exists()


def test_a_commit_that_another_repository_of_this_machine_has_is_no_loss(repo, tmp_path, aged):
    root, sp = scratch_root(tmp_path)
    c = cloned(repo, sp / "c")
    commit(c, "mine")
    git(repo, "fetch", "-q", str(c), "main:kept-here")
    git(c, "remote", "remove", "origin")
    aged(sp, 9 * 86400)
    tidy(root, run=True)
    assert c.exists()  # nobody was asked
    disk_sweep.sweep_scratchpads(root, set(), NOW, os.getuid(), True, lambda _: None, claude_home=tmp_path / "none", repos=[repo])  # fmt: skip
    assert not c.exists()


def test_a_look_starts_no_program_that_a_copy_names(repo, tmp_path, aged):
    root, sp = scratch_root(tmp_path)
    c = cloned(repo, sp / "c")
    ran = tmp_path / "ran"
    git(c, "config", "core.fsmonitor", f"touch {ran}; false")
    aged(sp, 9 * 86400)
    tidy(root, run=False)
    assert not ran.exists()


def test_a_session_of_any_claude_account_counts_as_alive(tmp_path, aged, monkeypatch):
    root, sp = scratch_root(tmp_path)
    build = sized(sp / "app" / "node_modules" / "f.js", 4)
    sized(sp / "app" / "main.js", 4)
    aged(sp / "app", 2 * 86400)
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    (home / ".claude").mkdir(parents=True)
    make(home / ".claude.json")  # a file, not an account's folder
    talk = make(home / ".claude-b" / "projects" / "-Users-x-dev-proj" / "sess-1.jsonl")
    lines: list[str] = []

    def run() -> None:
        disk_sweep.sweep_scratchpads(root, set(), NOW, os.getuid(), True, lines.append)

    os.utime(talk, (NOW - 3 * HOUR, NOW - 3 * HOUR))
    run()
    assert build.exists()
    os.utime(talk, (NOW - 30 * HOUR, NOW - 30 * HOUR))
    run()
    assert not build.exists() and (sp / "app" / "main.js").exists()
