"""RM-2 clean: practice changes nothing; only finished, pushed, unused folders and rebuildable caches ever go. Everything here
works on folders the test makes; Colima and lsof are fakes."""

from __future__ import annotations

import json
import os
import plistlib
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from hub_teams.resources import control, store
from scripts import resources_clean as clean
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
        self.containers: list[str] = []  # image id of each container
        self.pictures: list[str] = []  # "id\tname:tag\tsize\tcreated"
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
        if args[:2] == ["docker", "ps"]:
            out = "".join(f"c{i}\n" for i in range(len(self.containers)))
        if args[:2] == ["docker", "inspect"]:
            out = "\n".join(self.containers)
        if args[:2] == ["docker", "images"]:
            out = "\n".join(self.pictures)
        if "fstrim" in args:
            self.free += 5 * GIB
        return subprocess.CompletedProcess(args, 0, out, "")

    def run(self, free=None, **env: str) -> dict:
        # RM-7: "on" is the two leads' switch now; it is set as the pass asks for it, and taken back when it does not
        for kind in control.FILES:
            for lead in control.approvers():
                control.switch(self.state, kind, lead, env.get(kind, "").strip().lower() == "on")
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
def rig(tmp_path: Path, monkeypatch) -> Rig:
    monkeypatch.setattr(
        clean, "MIN_CACHE", 0
    )  # the tests' caches are tiny; the floor has its own test
    return Rig(tmp_path)


def written(path: Path, size: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as f:
        f.write(os.urandom(size))
        f.flush()
        os.fsync(f.fileno())
    return path


@pytest.mark.skipif(sys.platform != "darwin", reason="APFS copies")
def test_a_shared_copy_and_a_link_from_outside_free_nothing(tmp_path):
    mb = 1024**2
    written(tmp_path / "t" / "own", mb)
    source = written(tmp_path / "cache" / "shared", 4 * mb)
    subprocess.run(["/bin/cp", "-c", str(source), str(tmp_path / "t" / "copy")], check=True)
    os.link(written(tmp_path / "cache" / "linked", 2 * mb), tmp_path / "t" / "link")
    os.link(written(tmp_path / "t" / "twice", mb), tmp_path / "t" / "twice-again")
    assert 2 * mb <= clean.freed_by(tmp_path / "t") < 3 * mb  # "own" and "twice", once


def test_a_small_cache_is_left(rig, monkeypatch):
    work = rig.wt("work", ahead=True, venv=True)
    monkeypatch.setattr(clean, "MIN_CACHE", 200 * 1024**2)
    rig.free = 10 * GIB
    report = rig.run(caches="on")
    assert (work / ".venv").is_dir() and "caches" not in report["would_or_did"]
    assert [x["why"] for x in report["kept"]] == ["would free only 0 MB"]


def test_the_pass_stops_when_a_removal_does_not_pay(rig):
    made = [rig.wt(n, ahead=True, venv=True) for n in ("a1", "a2", "a3")]
    rig.free = 10 * GIB  # and stays there, whatever goes
    rig.run(caches="on")
    assert sum((p / ".venv").is_dir() for p in made) == 2
    assert any("freed less than half" in s for s in rig.said)


def test_a_folder_that_did_not_change_is_not_walked_again(rig, monkeypatch):
    rig.wt("done")
    walked: list[Path] = []
    monkeypatch.setattr(clean, "freed_by", lambda p: walked.append(p) or 7)
    rig.run()
    rig.now += 3600
    rig.run()
    assert len(walked) == 1 and rig.did()[0]["freed"] == 7
    rig.now += DAY
    rig.run()
    assert len(walked) == 2


def test_the_biggest_holders_are_listed_and_nothing_else_happens(rig, monkeypatch, capsys):
    written(rig.home / ".cache" / "big" / "f", 3 * 1024**2)
    written(rig.home / "dev" / "repo-wt" / "w" / "f", 1024**2)
    written(rig.home / "Documents" / "private", 5 * 1024**2)
    monkeypatch.setattr(clean.Path, "home", classmethod(lambda cls: rig.home))
    monkeypatch.setattr(clean.registry, "state_dir", lambda: rig.state)
    assert clean.main(["--biggest"]) == 0
    got = json.loads((rig.state / "clean-biggest.json").read_text())["biggest"]
    names = [Path(x["path"]).name for x in got if x["path"].startswith(str(rig.home))]
    assert names[:2] == ["big", "w"] and "Documents" not in capsys.readouterr().out
    assert not (rig.state / clean.REPORT).exists() and rig.did() == []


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
    assert report["modes"] == dict.fromkeys(clean.ACTIONS, "practice")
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
    [folder] = report["would_or_did"]["folders"]
    assert rig.did()[1]["freed"] == folder["bytes"], "the figure is the folder's own bytes"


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
    written(rig.home / clean.COLIMA_DISK, 100_000)
    rig.run(trim="on")
    assert not any("fstrim" in a for a in rig.ran), "there is room, and little to give back"
    rig.now += 3601
    rig.free = 10 * GIB
    rig.run()
    assert not any("fstrim" in a for a in rig.ran) and rig.did()[-1]["freed"] > 0
    rig.ran.clear()
    rig.run()
    assert not [a for a in rig.ran if a[0] == "colima"] and len(rig.did()) == 1, "once an hour"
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
    report = rig.run(trim="off", images="off", folders="off", caches="off")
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
    assert (got["RESOURCES_CLEAN_TRIM"], got["RESOURCES_CLEAN_FOLDERS"], got["RESOURCES_CLEAN_CACHES"]) == ("on", "", "")  # fmt: skip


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


OLD_BUILD = "2020-01-01 10:00:00 -0600 CST"
LIVE, BEFORE, NEXT, OLDER, NEWER = ("a" * 40, "b" * 40, "c" * 40, "d" * 40, "e" * 40)


def picture_of(tag: str, ident: str = "", built: str = OLD_BUILD) -> str:
    return f"sha:{ident or tag}\t{tag}\t460MB\t{built}"


def test_old_images_are_listed_and_never_removed(rig):
    rig.pictures = [picture_of("a:live", "used"), picture_of("a:also", "used"), picture_of("b:1"), "sha:bare\t<none>:<none>\t1MB\t" + OLD_BUILD]  # fmt: skip
    rig.containers = ["sha:used"]
    assert rig.run(images="on")["docker_listed_only"]["images_with_no_container"], (
        "listed with room to spare too"
    )
    assert rig.did() == [], "but nothing for the panel"
    rig.free = 10 * GIB
    report = rig.run(images="on")
    assert report["modes"]["images"] == "practice" and "images" not in report["would_or_did"]
    got = report["docker_listed_only"]
    assert [x["tag"] for x in got["images_with_no_container"]] == ["b:1"] and got["removable"] == []
    assert got["why_none_is_removable"] == "no keep list is set"
    assert (
        rig.did()[-1]["what"]
        == "1 Docker image with no container: listed only, none counted removable"
    )
    assert rig.did()[-1]["freed"] == 0 and rig.did()[-1]["practice"] is True
    docker = [a[1] for a in rig.ran if a[0] == "docker"]
    assert docker and set(docker) <= {"ps", "inspect", "images", "system"}


def listing(rig, text: str | None, **extra: str) -> dict:
    keep = rig.state / "keep.txt"
    keep.unlink(missing_ok=True)
    if text is not None:
        keep.write_text(text)
    rig.free = 10 * GIB
    return rig.run(keep_images_file=str(keep), image_names="app,web", **extra)["docker_listed_only"]


def test_only_what_the_keep_list_leaves_is_called_removable(rig):
    now = time.strftime("%Y-%m-%d %H:%M:%S +0000", time.gmtime(rig.now - DAY))
    rig.pictures = [picture_of(f"app:{c}") for c in (LIVE, BEFORE, NEXT, OLDER)]
    rig.pictures += [picture_of(f"web:{OLDER}"), picture_of(f"app:{NEWER}", built=now), picture_of(f"tcb:{OLDER}"), picture_of("web:latest")]  # fmt: skip
    good = f"live {LIVE}\nbefore {BEFORE}\nnext {NEXT}\n"
    got = listing(rig, good)
    assert (
        got["removable"] == [f"app:{OLDER}", f"web:{OLDER}"] and got["why_none_is_removable"] == ""
    )
    assert listing(rig, f"live {LIVE}\nbefore {BEFORE}\n")["removable"] == [f"app:{NEXT}", f"app:{OLDER}", f"web:{OLDER}"]  # fmt: skip
    for bad in (None, "", f"live {LIVE}\n", f"before {BEFORE}\n", good + "# note\n", good + "live abc\n", f"live {'f' * 40}\nbefore {BEFORE}\n"):  # fmt: skip
        got = listing(rig, bad)
        assert got["removable"] == [] and got["why_none_is_removable"], bad


def test_an_image_newer_than_the_keep_list_or_than_a_day_is_never_removable(rig):
    def built(at: float) -> str:
        return time.strftime("%Y-%m-%d %H:%M:%S +0000", time.gmtime(at))

    keep = f"live {LIVE}\nbefore {BEFORE}\n"
    base = [picture_of(f"app:{LIVE}"), picture_of(f"app:{BEFORE}")]
    rig.now += 30 * DAY  # old enough by age; still built after the list was written
    rig.pictures = [*base, picture_of(f"app:{OLDER}", built=built(time.time() + 3600))]
    assert listing(rig, keep)["removable"] == []
    rig.now = time.time() + 60  # built before the list, an hour ago: too young
    rig.pictures = [*base, picture_of(f"app:{OLDER}", built=built(time.time() - 3600))]
    assert listing(rig, keep)["removable"] == []


def test_a_lot_to_give_back_is_worth_a_trim_with_room_to_spare(rig, monkeypatch):
    monkeypatch.setattr(clean, "trim_room", lambda home, command: 6 * GIB)
    rig.run(trim="on")
    assert ["colima", "ssh", "--", "sudo", "fstrim", "/var/lib/docker"] in rig.ran


@pytest.mark.parametrize("state", ["rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG"])  # fmt: skip
def test_a_folder_in_the_middle_of_git_work_stays(rig, state):
    done = rig.wt("done")
    (Path(git(done, "rev-parse", "--absolute-git-dir")) / state).write_text("x")
    report = rig.run(folders="on")
    assert done.is_dir() and "in the middle" in gone_or_kept(report)[1]["done"]


def test_a_cache_git_does_not_ignore_or_tracks_stays(rig):
    tracked = rig.wt("tracked", ahead=True, venv=True)
    git(tracked, "add", "-f", ".venv/lib/x.py")
    git(tracked, "commit", "-qm", "kept on purpose")
    shown = rig.wt("shown", ahead=True)
    make(shown / ".gitignore", "node_modules/\n")  # .venv is no longer ignored here
    git(shown, "commit", "-qam", "no ignore")
    make(shown / ".venv" / "x")
    rig.free = 10 * GIB
    report = rig.run(caches="on")
    assert (tracked / ".venv").is_dir() and (shown / ".venv").is_dir()
    why = {Path(x["path"]).parent.name: x["why"] for x in report["kept"]}
    assert why == dict.fromkeys(
        ("tracked", "shown"), "git does not ignore it, or tracks files in it"
    )


def test_a_node_modules_another_folder_links_to_stays(rig):
    shared, user = rig.wt("shared", ahead=True), rig.wt("user", ahead=True)
    make(shared / "package-lock.json")
    make(shared / "node_modules" / "a.js")
    (user / "node_modules").symlink_to(shared / "node_modules")
    rig.free = 10 * GIB
    rig.run(caches="on")
    assert (shared / "node_modules" / "a.js").is_file()
