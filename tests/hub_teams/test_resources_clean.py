"""RM-2 clean: practice changes nothing; only finished, pushed, unused folders and rebuildable caches ever go. Everything here
works on folders the test makes; Colima and lsof are fakes."""

from __future__ import annotations

import json
import os
import plistlib
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from hub_teams.resources import clean, store
from tests.launchd_lib import plist_is_valid
from tests.scripts.test_disk_sweep import git, make

ROOT = Path(__file__).resolve().parents[2]
DAY = 24 * 3600
GIB = 1024**3


class Rig:
    def __init__(self, tmp: Path) -> None:
        self.home, self.state = tmp / "home", tmp / "state"
        self.state.mkdir()
        self.repo = self.home / "dev" / "repo"
        make(self.repo / ".gitignore", ".venv\nnode_modules/\n.env\n")
        make(self.repo / "uv.lock")
        git(self.repo, "init", "-qb", "main")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "first")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.now = time.time() + 2 * DAY  # ctime cannot be set: the clock moves, not the files
        self.used: set[str] | None = {"/nowhere"}
        self.later: set[str] | None = None  # what lsof says from its second answer on
        self.looks = 0
        self.free = 100 * GIB
        self.ran: list[list[str]] = []
        self.colima = True
        self.said: list[str] = []

    def wt(self, name: str, ahead: bool = False, venv: bool = False) -> Path:
        path = self.home / "dev" / "repo-wt" / name
        git(self.repo, "worktree", "add", "-q", "-b", name, str(path))
        if ahead:
            make(path / "work.txt", name)
            git(path, "add", "-A")
            git(path, "commit", "-qm", name)
        if venv:
            make(path / ".venv" / "lib" / "x.py", "x" * 5000)
        return path

    def busy(self) -> set[str] | None:
        self.looks += 1
        return self.later if self.later is not None and self.looks > 1 else self.used

    def command(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        self.ran.append(args)
        out = ""
        if args[:2] == ["colima", "status"] and not self.colima:
            return subprocess.CompletedProcess(args, 1, "", "not running")
        if "df" in args:
            out = "Filesystem 1024-blocks Used Available Capacity Mounted\n/dev/vdb1 100 0 100 0% /var/lib/docker\n"
        if "fstrim" in args:
            self.free += 5 * GIB
        return subprocess.CompletedProcess(args, 0, out, "")

    def run(self, free=None, **env: str) -> dict:
        c = clean.Cleaner(
            self.state,
            self.home,
            [self.repo],
            {f"RESOURCES_CLEAN_{k.upper()}": v for k, v in env.items()},
            command=self.command,
            busy=self.busy,
            free=free or (lambda: self.free),
            clock=lambda: self.now,
            say=self.said.append,
        )
        c.run()
        return json.loads((self.state / clean.REPORT).read_text())

    def did(self) -> list[dict]:
        return store.did(self.state)


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    return Rig(tmp_path)


def gone_or_kept(report: dict) -> tuple[set[str], dict[str, str]]:
    would = {Path(x["path"]).name for x in report["would_or_did"].get("folders", [])}
    return would, {Path(x["path"]).name: x["why"] for x in report["kept"]}


def folders(rig: Rig) -> dict[str, Path]:
    made = {n: rig.wt(n) for n in ("done", "dirty", "busy", "eng1")}
    made["unmerged"] = rig.wt("unmerged", ahead=True)
    made["unpushed"] = rig.wt("unpushed", ahead=True)
    git(rig.repo, "merge", "-q", "unpushed")  # in the local main, not in what was pushed
    make(made["dirty"] / "note.txt")
    rig.used = {str(made["busy"] / "a.py")}
    return made


def test_a_typo_never_switches_anything_on():
    for value in ("", "On ", "yes", "1", "practise", "true"):
        got = clean.mode("folders", {"RESOURCES_CLEAN_FOLDERS": value})
        assert got == ("on" if value == "On " else "practice"), value
    assert clean.mode("trim", {"RESOURCES_CLEAN_TRIM": "off"}) == "off"


def test_practice_is_the_default_and_changes_nothing(rig):
    made = folders(rig)
    make(made["done"] / ".venv" / "lib" / "x.py")
    rig.free = 10 * GIB
    report = rig.run()
    assert all(p.is_dir() for p in made.values()) and (made["done"] / ".venv").is_dir()
    assert not any("fstrim" in a for a in rig.ran)
    assert report["modes"] == {"trim": "practice", "folders": "practice", "caches": "practice"}
    would, kept = gone_or_kept(report)
    assert would == {"done"}
    assert kept["dirty"] == "uncommitted or untracked files" and kept["busy"] == "a process uses it"
    assert kept["eng1"] == "a member's base worktree"
    assert "unmerged" not in would | set(kept) and "unpushed" not in would | set(kept)
    assert all(d["practice"] for d in rig.did())
    assert [d["what"] for d in rig.did()] == [
        "trim the Docker disk (deletes nothing)",
        "remove 1 finished work folder: done",
    ]
    assert rig.did()[1]["freed"] == 0, "no guess is shown as a fact"


def test_the_same_finding_is_written_once_a_day(rig):
    rig.wt("done")
    rig.run()
    rig.now += 1800
    rig.run()
    assert len(rig.did()) == 1
    rig.now += DAY
    rig.run()
    assert len(rig.did()) == 2


def test_switched_on_only_the_finished_pushed_unused_folder_goes(rig):
    made = folders(rig)
    rig.run(folders="on")
    assert [n for n, p in made.items() if not p.exists()] == ["done"]
    assert rig.did()[0]["practice"] is False


def test_the_practice_flag_beats_the_switches(rig):
    done = rig.wt("done")
    c = clean.Cleaner(rig.state, rig.home, [rig.repo], {"RESOURCES_CLEAN_FOLDERS": "on"}, practice=True,
                      busy=lambda: rig.used, free=lambda: rig.free, clock=lambda: rig.now, command=rig.command)  # fmt: skip
    c.run()
    assert done.is_dir() and c.modes["folders"] == "practice"


def test_a_folder_worked_in_today_and_an_unknown_use_stay(rig):
    done = rig.wt("done")
    rig.now = time.time()
    assert gone_or_kept(rig.run(folders="on"))[1]["done"] == "worked in within the last day"
    rig.now += 2 * DAY
    rig.used = None
    rig.run(folders="on", caches="on")
    assert done.is_dir() and any("cannot tell what is in use" in s for s in rig.said)


def test_caches_go_only_when_the_disk_is_low_and_only_rebuildable_ones(rig):
    idle = rig.wt("idle", ahead=True, venv=True)
    make(idle / "node_modules" / "a.js")  # no package-lock.json: nothing to rebuild it from
    shared = rig.wt("shared", ahead=True, venv=True)
    user = rig.wt("user", ahead=True)
    (user / ".venv").symlink_to(shared / ".venv")
    base = rig.wt("lead", ahead=True, venv=True)
    rig.run(caches="on")
    assert (idle / ".venv").is_dir(), "there is room: nothing is cleared"
    rig.free = 10 * GIB
    report = rig.run()
    assert (idle / ".venv").is_dir() and [Path(x["path"]).parent.name for x in report["would_or_did"]["caches"]] == ["idle"]  # fmt: skip
    report = rig.run(caches="on")
    assert not (idle / ".venv").exists() and (idle / "work.txt").is_file()
    assert (idle / "node_modules").is_dir() and (base / ".venv").is_dir()
    assert (shared / ".venv").is_dir() and (user / ".venv").is_symlink()
    why = {Path(x["path"]).parent.name: x["why"] for x in report["kept"]}
    assert why["shared"] == "user uses it" and why["idle"] == "no package-lock.json to rebuild it from"  # fmt: skip


def test_caches_stop_once_there_is_enough(rig):
    made = [rig.wt(n, ahead=True, venv=True) for n in ("a1", "a2", "a3")]

    def free() -> int:  # every cache that goes gives 8 GiB back
        return 10 * GIB + 8 * GIB * sum(not (p / ".venv").exists() for p in made)

    rig.run(free=free, caches="on")
    assert sum((p / ".venv").is_dir() for p in made) == 1
    assert rig.did()[-1]["freed"] == 16 * GIB


def test_trim_when_low_at_most_hourly_and_only_runs_when_switched_on(rig):
    held = rig.home / clean.COLIMA_DISK
    make(held, "x" * 100_000)
    rig.run(trim="on")
    assert rig.ran == [], "there is room"
    rig.free = 10 * GIB
    rig.run()
    assert not any("fstrim" in a for a in rig.ran) and rig.did()[-1]["freed"] > 0
    rig.ran.clear()
    rig.run()
    assert rig.ran == [] and len(rig.did()) == 1, "once an hour: Colima is not even asked"
    rig.now += 3601
    rig.ran.clear()
    rig.run()
    assert rig.ran and len(rig.did()) == 1, "looked at again, not written to the panel again"
    rig.now += 3601
    rig.run(trim="on")
    assert ["colima", "ssh", "--", "sudo", "fstrim", "/var/lib/docker"] in rig.ran
    assert rig.did()[-1] == {**rig.did()[-1], "practice": False, "freed": 5 * GIB}
    rig.now += 3601
    rig.ran.clear()
    rig.colima = False
    rig.run(trim="on")
    assert not any("fstrim" in a for a in rig.ran) and len(rig.did()) == 2


def test_off_looks_at_nothing(rig):
    rig.wt("done")
    rig.free = 10 * GIB
    report = rig.run(trim="off", folders="off", caches="off")
    assert report["would_or_did"] == {} and rig.ran == [] and rig.did() == []
    shutil.rmtree(rig.state)


def test_the_installer_puts_the_clean_pass_in_practice_unless_a_switch_is_given(tmp_path):
    ctl = tmp_path / "launchctl"  # a job is loaded from its bootstrap on, and running
    up = f"{tmp_path}/loaded-"
    ctl.write_text(
        '#!/bin/sh\ncase "$1" in\n'
        f'  bootstrap) touch "{up}$(basename "$3" .plist)" ;;\n'
        f'  print) [ -e "{up}${{2##*/}}" ] && echo "state = running" ;;\n'
        f'  bootout) rm -f "{up}${{2##*/}}" ;;\nesac\n'
    )
    ctl.chmod(0o755)
    agents = tmp_path / "agents"
    script = ROOT / "integrations" / "launchd" / "install-resources.sh"
    env = {**os.environ, "AGENTS_DIR": str(agents), "LAUNCHCTL": str(ctl), "HOME": str(tmp_path), "SKIP_LINT": "1",
           "RESOURCES_CLEAN_TRIM": "on", "LAUNCHD_VERIFY_S": "0"}  # fmt: skip
    for name in ("RESOURCES_CLEAN_FOLDERS", "RESOURCES_CLEAN_CACHES"):
        env.pop(name, None)
    subprocess.run([str(script)], capture_output=True, env=env, check=True)
    assert not agents.exists(), "nothing by default"
    done = subprocess.run([str(script), "--load"], capture_output=True, text=True, env=env, timeout=60)  # fmt: skip
    plist = agents / "com.agent-infra.resources-clean.plist"
    assert done.returncode == 0 and plist_is_valid(plist), done.stderr
    got = plistlib.loads(plist.read_bytes())["EnvironmentVariables"]
    assert (got["RESOURCES_CLEAN_TRIM"], got["RESOURCES_CLEAN_FOLDERS"], got["RESOURCES_CLEAN_CACHES"]) == ("on", "practice", "practice")  # fmt: skip


def test_a_process_that_comes_in_between_keeps_the_folder_and_the_cache(rig):
    done = rig.wt("done")
    work = rig.wt("work", ahead=True, venv=True)
    rig.free = 10 * GIB
    rig.later = {str(done / "a"), str(work / "b")}
    report = rig.run(folders="on", caches="on")
    assert done.is_dir() and (work / ".venv").is_dir()
    why = {Path(x["path"]).name: x["why"] for x in report["kept"]}
    assert why == {"done": "a process uses it", ".venv": "came into use"}


def test_a_cache_in_use_or_of_a_folder_worked_in_today_stays(rig):
    work = rig.wt("work", ahead=True, venv=True)

    def listed(**env: str) -> int:
        return len(rig.run(**env)["would_or_did"].get("caches", []))

    assert listed() == 0, "there is room: practice names nothing either"
    rig.free = 10 * GIB
    rig.used = {str(work / "run.py")}
    assert listed() == 0 and listed(caches="on") == 0 and (work / ".venv").is_dir()
    rig.used, rig.now = {"/nowhere"}, time.time()
    assert listed() == 0 and listed(caches="on") == 0 and (work / ".venv").is_dir()
    rig.now += 2 * DAY
    assert listed() == 1 and (work / ".venv").is_dir()
    rig.run(caches="on")
    assert not (work / ".venv").exists()
