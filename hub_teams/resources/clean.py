"""RESOURCE-MANAGER step 2, clean: `python -m hub_teams.resources.clean [--practice]`, one pass.

Practice is the default: it writes what it would do (`did.jsonl`, which the panel shows, and `clean-report.json`, which says why
everything else stays) and changes nothing else. Each action has its own switch, RESOURCES_CLEAN_TRIM / _FOLDERS / _CACHES =
off | practice | on; anything else means practice. In this order:

1. trim the Docker disk (it deletes nothing): under 25 GB free, at most once an hour;
2. finished work folders: merged into the pushed main, clean, no process inside, untouched for 24 h;
3. rebuildable caches (.venv, node_modules, each with its lock file) of folders untouched for 24 h: only under 25 GB free, the
   longest idle first, until there is enough.

Only folders under `<repo>-wt/` are looked at. The program cannot see the hub's cards, so the design's shorter rule ("an hour
after shipping, no open card") is not used: 24 h stays."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import shutil
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from foundry.ship import worktrees
from hub_teams import registry
from hub_teams.resources import store
from scripts import disk_sweep

LOW = 25 * 1024**3
TRIM_EVERY_S = 3600
IDLE_S = disk_sweep.STALE_S
# a practice line is written again only after this long, or when what it names changed: the panel shows the last 8 lines
SAY_AGAIN_S = {"trim": 6 * 3600, "folders": 86400, "caches": 86400}
CACHES = {".venv": "uv.lock", "node_modules": "package-lock.json"}  # folder -> what rebuilds it
ACTIONS = ("trim", "folders", "caches")
REPORT, STATE, LOCK = "clean-report.json", "clean-state.json", "clean.lock"
COLIMA_DISK = ".colima/_lima/_disks/colima/datadisk"


def mode(action: str, env: Mapping[str, str]) -> str:
    value = env.get(f"RESOURCES_CLEAN_{action.upper()}", "").strip().lower()
    return value if value in ("off", "on") else "practice"  # a typo never switches anything on


def tree_bytes(path: Path) -> int:
    """Space as `du` counts it (no links followed, a hard link once). APFS copies count in full, so removing frees less."""
    seen: set[int] = set()
    total = 0
    for folder, dirs, files in os.walk(path, followlinks=False):
        for name in (*dirs, *files):
            with contextlib.suppress(OSError):
                st = os.lstat(os.path.join(folder, name))
                if st.st_ino not in seen:
                    seen.add(st.st_ino)
                    total += st.st_blocks * 512
    return total


def trim_room(home: Path, command: Callable[[list[str]], Any]) -> int | None:
    """What a trim could give back, by reading only: what the image holds on this disk less what Docker uses inside it."""
    done = command(["colima", "ssh", "--", "df", "-kP", "/var/lib/docker"])
    try:
        held = (home / COLIMA_DISK).stat().st_blocks * 512
        used = int(done.stdout.strip().splitlines()[-1].split()[2]) * 1024
    except (OSError, ValueError, IndexError):
        return None
    return max(0, held - used)


class Cleaner:
    def __init__(
        self,
        state: Path,
        home: Path,
        repos: list[Path],
        env: Mapping[str, str],
        practice: bool = False,
        command: Callable[[list[str]], Any] = disk_sweep._run,  # noqa: SLF001
        busy: Callable[[], set[str] | None] = worktrees.busy_paths,
        free: Callable[[], int] | None = None,
        clock: Callable[[], float] = time.time,
        say: Callable[[str], None] = print,
    ) -> None:
        self.state, self.home, self.repos, self.command = state, home, repos, command
        self.busy, self.clock, self.say = busy, clock, say
        self.free = free or (lambda: shutil.disk_usage(home).free)
        self.modes = {
            a: "practice" if practice and mode(a, env) == "on" else mode(a, env) for a in ACTIONS
        }
        try:
            self.memory: dict[str, Any] = dict(json.loads((state / STATE).read_text()))
        except (OSError, ValueError, TypeError):
            self.memory = {}
        self.would: dict[str, list[dict[str, Any]]] = {}
        self.kept: list[dict[str, str]] = []

    def run(self) -> None:
        self.trim()
        used = self.busy() if self.modes["folders"] != "off" or self.modes["caches"] != "off" else None  # fmt: skip
        if used is None and (self.modes["folders"] != "off" or self.modes["caches"] != "off"):
            self.say("cannot tell what is in use (lsof failed): no folder is touched")
        elif used is not None:
            gone = self.folders(used)
            self.caches(used, gone)
        report = {
            "at": _iso(self.clock()),
            "free_bytes": self.free(),
            "modes": self.modes,
            "would_or_did": self.would,  # "bytes" as du counts them
            "kept": self.kept,
        }
        (self.state / REPORT).write_text(json.dumps(report, indent=1))
        (self.state / STATE).write_text(json.dumps(self.memory))

    def note(self, action: str, names: list[str], what: str, freed: int) -> None:
        """One line for the panel. In practice the same finding is not written on every pass."""
        practice = self.modes[action] != "on"
        now = self.clock()
        last = self.memory.get(action) or {}
        again = SAY_AGAIN_S[action]
        if practice and last.get("names") == names and now - last.get("at", 0) < again:
            return
        self.memory[action] = {"at": now, "names": names}
        line = {"at": _iso(now), "what": what[:80], "freed": freed, "practice": practice}
        with (self.state / store.DID).open("a") as f:
            f.write(json.dumps(line) + "\n")
        self.say(f"{'would: ' if practice else ''}{what}")

    # 1
    def trim(self) -> None:
        if self.modes["trim"] == "off" or self.free() >= LOW:
            return
        if self.clock() - self.memory.get("trim_tried", 0) < TRIM_EVERY_S:
            return
        self.memory["trim_tried"] = self.clock()
        practice = self.modes["trim"] != "on"
        before = self.free()
        if not disk_sweep.trim_colima(not practice, self.say, self.command):  # only when it runs
            return
        if practice:
            freed = trim_room(self.home, self.command) or 0
            self.say(f"a trim could give back up to {freed / 2**30:.1f} GB")
        else:
            freed = max(0, self.free() - before)
        self.would["trim"] = [{"path": str(self.home / COLIMA_DISK), "bytes": freed}]
        self.note("trim", [], "trim the Docker disk (deletes nothing)", freed)

    # 2
    def _stays(self, wt: worktrees.Worktree, found: list[worktrees.Worktree], used: set[str] | None) -> str:  # fmt: skip
        if self.clock() - disk_sweep.last_worked(wt.path) < IDLE_S:
            return "worked in within the last day"
        return worktrees.kept_because(wt, found, used)

    def folders(self, used: set[str]) -> set[Path]:
        """The folders that went, or in practice would go."""
        if self.modes["folders"] == "off":
            return set()
        real = self.modes["folders"] == "on"
        out: list[dict[str, Any]] = []
        gone: set[Path] = set()
        freed = 0
        for repo in self.repos:
            found = worktrees.listed(repo)
            for wt in found:
                if wt.branch == "main" or not wt.path.is_dir():
                    continue
                # "pushed" and "merged" in one: its commit is part of main as the remote has it
                if worktrees.git(repo, "merge-base", "--is-ancestor", wt.head, "refs/remotes/origin/main").returncode:  # fmt: skip
                    continue
                why = self._stays(wt, found, used)
                if not why:
                    size = tree_bytes(wt.path)
                    if real:  # looked again right before: a process may have come in meanwhile
                        why = self._stays(wt, worktrees.listed(repo), self.busy())
                        if not why:
                            before = self.free()
                            why = worktrees.remove(repo, wt)
                            freed += max(0, self.free() - before)
                if why:
                    self.kept.append({"path": str(wt.path), "why": why})
                    continue
                gone.add(wt.path)
                out.append({"path": str(wt.path), "bytes": size})
        if out:
            names = sorted(Path(o["path"]).name for o in out)
            self.would["folders"] = out
            what = f"remove {len(out)} finished work folder{'s' if len(out) > 1 else ''}: {', '.join(names)}"
            self.note("folders", names, what, freed)
        return gone

    # 3
    def _rebuildable(self, used: set[str]) -> list[tuple[float, Path, Path]]:
        """(last worked in, the worktree, the cache folder), the longest idle first."""
        out = []
        for repo in self.repos:
            found = worktrees.listed(repo)
            linked = {(o.path / ".venv").resolve(): o.path for o in found if (o.path / ".venv").is_symlink()}  # fmt: skip
            for wt in found:
                if wt.locked or not wt.path.is_dir() or worktrees.BASE.fullmatch(wt.path.name):
                    continue
                if worktrees.in_use(wt.path, used):
                    continue
                worked = disk_sweep.last_worked(wt.path)
                if self.clock() - worked < IDLE_S:
                    continue
                for name, lock in CACHES.items():
                    cache = wt.path / name
                    if cache.is_symlink() or not cache.is_dir():
                        continue
                    if not (wt.path / lock).is_file():
                        self.kept.append({"path": str(cache), "why": f"no {lock} to rebuild it from"})  # fmt: skip
                    elif cache.resolve() in linked:
                        self.kept.append({"path": str(cache), "why": f"{linked[cache.resolve()].name} uses it"})  # fmt: skip
                    else:
                        out.append((worked, wt.path, cache))
        return sorted(out)

    def caches(self, used: set[str], gone: set[Path]) -> None:
        if self.modes["caches"] == "off" or self.free() >= LOW:
            return
        real = self.modes["caches"] == "on"
        out: list[dict[str, Any]] = []
        freed = 0
        for _, wt, cache in self._rebuildable(used):
            if wt in gone:
                continue  # the whole folder goes
            if real and self.free() >= LOW:
                break
            size = tree_bytes(cache)
            if real:
                now_used = self.busy()
                if now_used is None or worktrees.in_use(wt, now_used) or self.clock() - disk_sweep.last_worked(wt) < IDLE_S:  # fmt: skip
                    self.kept.append({"path": str(cache), "why": "came into use"})
                    continue
                before = self.free()
                shutil.rmtree(cache, ignore_errors=True)
                freed += max(0, self.free() - before)
            out.append({"path": str(cache), "bytes": size})
        if out:
            names = [o["path"] for o in out]
            self.would["caches"] = out
            what = f"clear {len(out)} rebuildable cache{'s' if len(out) > 1 else ''} of idle work folders, oldest first"
            self.note("caches", names, what, freed)


def _iso(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


@contextlib.contextmanager
def only_one(state: Path) -> Iterator[bool]:
    with (state / LOCK).open("w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="python -m hub_teams.resources.clean")
    ap.add_argument("--practice", action="store_true", help="change nothing, whatever the switches say")  # fmt: skip
    args = ap.parse_args(argv)
    state, home = registry.state_dir(), Path.home()
    repos = [home / r for r in disk_sweep.REPOS if (home / r).is_dir()]
    with only_one(state) as mine:
        if not mine:
            print("another clean pass is running")
            return 0
        say = lambda line: print(f"{_iso(time.time())} {line}", flush=True)  # noqa: E731  the job's log
        Cleaner(state, home, repos, os.environ, practice=args.practice, say=say).run()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
