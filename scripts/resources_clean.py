"""RESOURCE-MANAGER step 2, clean: `python -m scripts.resources_clean [--practice]`, one pass. It is a host program here, not in
`hub_teams/`: that package goes into the hub's image, and `foundry` (which removes a finished work folder) does not.

Practice is the default: it writes what it would do (`did.jsonl`, which the panel shows, and `clean-report.json`, which says why
everything else stays) and changes nothing else. An action is real only while both Agent Hub leads have switched it on for the
code that is running (`hub_teams/resources/control.py`); RESOURCES_CLEAN_TRIM / _FOLDERS / _CACHES can only hold one back
(`off` skips it, `practice` or a typo keeps it in practice). Paused (same file): nothing is done, the pass still looks. The
pause is asked again right before each step. In this order:

1. trim the Docker disk (it deletes nothing): under 25 GB free, or more than 5 GB to give back; at most once an hour.
   Docker images no container was made from are LISTED in the report on every pass, by tag (a panel line only under 25 GB
   free). Which would be removable comes from a keep
   list their owner writes (RESOURCES_CLEAN_KEEP_IMAGES_FILE, for the names in RESOURCES_CLEAN_IMAGE_NAMES, tag = commit):
   `live <commit>`, `before <commit>`, `next <commit>` lines. Anything unclear and none is. Nothing of Docker is removed or
   pruned, whatever the switches say;
2. finished work folders: merged into the pushed main, clean, no process inside, untouched for 24 h;
3. rebuildable caches (.venv, node_modules, each with its lock file) of folders untouched for 24 h: only under 25 GB free, the
   longest idle first, until there is enough.

A size here is what removing would really give back: APFS copies (uv makes them) share their blocks, so `du` says far more.
A cache that would free less than 200 MB is left, and the pass stops clearing when a removal frees less than half of it.

Only folders under `<repo>-wt/` are looked at. The program cannot see the hub's cards, so the design's shorter rule ("an hour
after shipping, no open card") is not used: 24 h stays."""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import fcntl
import functools
import json
import os
import re
import shutil
import stat
import struct
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from foundry.ship import worktrees
from hub_teams import registry
from hub_teams.resources import control, store
from scripts import disk_sweep

LOW = 25 * 1024**3
MIN_CACHE = 200 * 1024**2  # a rebuild is not worth less
SIZE_KEPT_S = 86400  # a folder that did not change is not walked again for a day
TRIM_EVERY_S = 3600
TRIM_OVER = 5 * 1024**3  # this much to give back is worth a trim even with room to spare
IDLE_S = disk_sweep.STALE_S
# a practice line is written again only after this long, or when what it names changed: the panel shows the last 8 lines
SAY_AGAIN_S = {"trim": 6 * 3600, "images": 86400, "folders": 86400, "caches": 86400}
CACHES = {".venv": "uv.lock", "node_modules": "package-lock.json"}  # folder -> what rebuilds it
ACTIONS = ("trim", "images", "folders", "caches")
IMAGE_OLD_S = 86400  # younger is never removable: the keep list can lag a new release
KEEP_LINE = re.compile(r"(live|before|next) ([0-9a-f]{40})")
REPORT, STATE, LOCK = "clean-report.json", "clean-state.json", "clean.lock"
COLIMA_DISK = ".colima/_lima/_disks/colima/datadisk"


def mode(action: str, env: Mapping[str, str]) -> str:
    value = env.get(f"RESOURCES_CLEAN_{action.upper()}", "").strip().lower()
    return value if value in ("off", "on") else "practice"  # a typo never switches anything on


class _AttrList(ctypes.Structure):  # struct attrlist
    _fields_ = [("bitmapcount", ctypes.c_ushort), ("reserved", ctypes.c_ushort), ("commonattr", ctypes.c_uint32),
                ("volattr", ctypes.c_uint32), ("dirattr", ctypes.c_uint32), ("fileattr", ctypes.c_uint32),
                ("forkattr", ctypes.c_uint32)]  # fmt: skip


@functools.lru_cache(maxsize=1)
def _getattrlist() -> Any:
    return getattr(ctypes.CDLL(None), "getattrlist", None)  # macOS only


def own_bytes(path: str, st: os.stat_result) -> int:
    """The bytes of one file that no other file shares (ATTR_CMNEXT_PRIVATESIZE); 0 when macOS will not say. Elsewhere there
    are no shared copies to tell apart."""
    call = _getattrlist()
    if call is None:
        return st.st_blocks * 512
    want, got = _AttrList(5, 0, 0, 0, 0, 0, 0x8), ctypes.create_string_buffer(64)
    # options: FSOPT_ATTR_CMN_EXTENDED (the fork field is the extended one) | FSOPT_NOFOLLOW
    if call(os.fsencode(path), ctypes.byref(want), got, ctypes.c_size_t(64), ctypes.c_ulong(0x21)):
        return 0
    return max(0, struct.unpack_from("<q", got.raw, 4)[0])


def freed_by(path: Path) -> int:
    """What removing this file or folder would give back, never more: shared blocks and a file also linked from outside count
    for nothing."""
    names = (
        [(str(path.parent), [path.name])]
        if path.is_file()
        else ((d, f) for d, _, f in os.walk(path, followlinks=False))
    )
    total = 0
    linked: dict[int, list[int]] = {}  # inode -> [links seen here, links it has, bytes]
    for folder, files in names:
        for name in files:
            full = os.path.join(folder, name)
            with contextlib.suppress(OSError):
                st = os.lstat(full)
                if not stat.S_ISREG(st.st_mode):
                    continue
                if st.st_nlink == 1:
                    total += own_bytes(full, st)
                elif st.st_ino in linked:
                    linked[st.st_ino][0] += 1
                else:
                    linked[st.st_ino] = [1, st.st_nlink, own_bytes(full, st)]
    return total + sum(size for seen, has, size in linked.values() if seen >= has)


def biggest(home: Path, n: int = 10) -> list[dict[str, Any]]:
    """The biggest real holders among work folders, checkouts and caches: a list only. Nothing under the user's own document
    folders is opened."""
    dev = home / "dev"
    roots = [p for d in dev.glob("*") for p in (d.glob("*") if d.name.endswith("-wt") else [d])]
    for folder in (home / ".cache", home / "Library" / "Caches", home / ".local" / "share"):
        roots += folder.glob("*")
    roots += [home / ".npm", home / COLIMA_DISK, Path(f"/private/tmp/claude-{os.getuid()}")]
    sizes = [(freed_by(r), r) for r in roots if r.exists() and not r.is_symlink()]
    return [
        {"path": str(r), "bytes": b} for b, r in sorted(sizes, reverse=True, key=lambda x: x[0])[:n]
    ]


def keep_list(path: Path) -> tuple[set[str], set[str], float] | str:
    """(the live and before commits, every commit to keep, when the list was written), or why it cannot be trusted."""
    try:
        written = path.stat().st_mtime
        lines = [x.strip() for x in path.read_text().splitlines() if x.strip()]
    except (OSError, UnicodeDecodeError):
        return "the keep list cannot be read"
    got = [m for x in lines if (m := KEEP_LINE.fullmatch(x))]
    if len(got) != len(lines):
        return "the keep list has a line that does not fit"
    if not {"live", "before"} <= {m[1] for m in got}:
        return "the keep list names no live or no before release"
    return {m[2] for m in got if m[1] != "next"}, {m[2] for m in got}, written


def held_bytes(disk: Path) -> int:
    return own_bytes(str(disk), disk.stat())


def trim_room(home: Path, command: Callable[[list[str]], Any], held_of: Callable[[Path], int] = held_bytes) -> int | None:  # fmt: skip
    """What a trim could give back, by reading only: what the image holds on this disk less what Docker uses inside it."""
    done = command(["colima", "ssh", "--", "df", "-kP", "/var/lib/docker"])
    try:
        held = held_of(home / COLIMA_DISK)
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
        held: Callable[[Path], int]
        | None = None,  # what the disk image takes on this disk (the simulator's is made up)
    ) -> None:
        self.state, self.home, self.repos, self.command = state, home, repos, command
        self.keep_file = env.get("RESOURCES_CLEAN_KEEP_IMAGES_FILE", "").strip()
        names = env.get("RESOURCES_CLEAN_IMAGE_NAMES", "")
        self.image_names = {x.strip() for x in names.split(",") if x.strip()}
        self.busy, self.clock, self.say, self.held = busy, clock, say, held
        self.free = free or (lambda: shutil.disk_usage(home).free)
        self.paused = lambda: control.paused(state)  # asked again before every real step
        self.modes = {a: self._mode(a, env, practice) for a in ACTIONS}
        try:
            self.memory: dict[str, Any] = dict(json.loads((state / STATE).read_text()))
        except (OSError, ValueError, TypeError):
            self.memory = {}
        self.would: dict[str, list[dict[str, Any]]] = {}
        self.listed: dict[str, Any] = {}  # Docker's, looked at and left
        self.kept: list[dict[str, str]] = []

    def _mode(self, action: str, env: Mapping[str, str], practice: bool) -> str:
        """off, practice or on. The switch is the leads' record for this very code; the environment and a pause only hold back."""
        if mode(action, env) == "off":
            return "off"
        held = env.get(f"RESOURCES_CLEAN_{action.upper()}", "").strip().lower()
        if practice or held not in ("", "on") or self.paused():
            return "practice"
        return "on" if control.switched_on(self.state, action) else "practice"

    def run(self) -> None:
        self.trim()
        self.images()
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
            "paused": self.paused(),
            "would_or_did": self.would,  # "bytes": what removing gives back (`freed_by`)
            "kept": self.kept,
            "docker_listed_only": self.listed,
        }
        (self.state / REPORT).write_text(json.dumps(report, indent=1))
        self._remember()

    def _remember(self) -> None:
        tmp = self.state / f"{STATE}.tmp"
        tmp.write_text(json.dumps(self.memory))
        tmp.replace(self.state / STATE)

    def note(self, action: str, names: list[str], what: str, freed: int) -> None:
        """One line for the panel. In practice the same finding is not written on every pass."""
        practice = self.modes[action] != "on"
        now = self.clock()
        last = self.memory.get(action) or {}
        again = SAY_AGAIN_S[action]
        if practice and last.get("names") == names and 0 <= now - last.get("at", 0) < again:
            return
        self.memory[action] = {"at": now, "names": names}
        line = {"at": _iso(now), "what": what[:80], "freed": freed, "practice": practice}
        with (self.state / store.DID).open("a") as f:
            f.write(json.dumps(line) + "\n")
        self.say(f"{'would: ' if practice else ''}{what}")

    def _size(self, path: Path, stamp: float) -> int:
        """`freed_by`, remembered while the work folder's own stamp stands."""
        sizes = self.memory.setdefault("sizes", {})
        was = sizes.get(str(path))
        if was and was[0] == stamp and 0 <= self.clock() - was[1] < SIZE_KEPT_S:
            return was[2]
        size = freed_by(path)
        sizes[str(path)] = [stamp, self.clock(), size]
        return size

    # 1
    def trim(self) -> None:
        if self.modes["trim"] == "off":
            return
        now = self.clock()
        # a saved time that is still to come means the clock jumped back: go now, or it is held off until the clock catches up
        if 0 <= now - self.memory.get("trim_tried", 0) < TRIM_EVERY_S:
            return
        self.memory["trim_tried"] = now
        self._remember()  # before the machine is asked: a pass that dies half way must not trim again within the hour
        if self.command(["colima", "status"]).returncode != 0:
            return
        made_up = {"held_of": self.held} if self.held else {}
        room = trim_room(self.home, self.command, **made_up)
        if self.free() >= LOW and (room or 0) <= TRIM_OVER:
            return
        practice = self.modes["trim"] != "on"
        before = self.free()
        if not practice and self.paused():
            return
        if not disk_sweep.trim_colima(not practice, self.say, self.command):
            return
        if practice:
            freed = room or 0
            self.say(f"a trim could give back up to {freed / 2**30:.1f} GB")
        else:
            freed = max(0, self.free() - before)
        self.would["trim"] = [{"path": str(self.home / COLIMA_DISK), "bytes": freed}]
        self.note("trim", [], "trim the Docker disk (deletes nothing)", freed)

    def _lines(self, args: list[str]) -> list[str] | None:
        done = self.command(args)
        return done.stdout.split("\n") if done.returncode == 0 else None

    def images(self) -> None:
        """Listed only, by tag: images no container (running or stopped) was made from, and what Docker
        says its volumes and build cache hold. None of it counts as removable."""
        if self.modes["images"] == "off":
            return
        ids = self._lines(["docker", "ps", "-aq", "--no-trunc"])
        ids = None if ids is None else [x for x in ids if x]
        used = self._lines(["docker", "inspect", "--format", "{{.Image}}", *ids]) if ids else ids
        listing = self._lines(["docker", "images", "--no-trunc", "--format", "{{.ID}}\t{{.Repository}}:{{.Tag}}\t{{.Size}}\t{{.CreatedAt}}"])  # fmt: skip
        if used is None or listing is None:
            return  # cannot tell what is used: nothing is called unused
        images = []  # (tag, created, size by Docker) with no container
        for line in listing:
            f = line.split("\t")
            if len(f) != 4 or f[0] in used or "<none>" in f[1]:
                continue
            with contextlib.suppress(ValueError):
                built = datetime.strptime(f[3][:25], "%Y-%m-%d %H:%M:%S %z").timestamp()
                images.append((f[1], built, f[2]))
        gone, why = self._could_go(images, listing)
        totals = self._lines(["docker", "system", "df", "--format", "{{.Type}}\t{{.Size}}\t{{.Reclaimable}}"])  # fmt: skip
        self.listed = {
            "images_with_no_container": [{"tag": t, "size_by_docker": z} for t, _, z in images],
            "removable": gone,  # still only listed: their owner has not said yes
            "why_none_is_removable": why,
            "docker_by_its_count": [x for x in totals or [] if x],
        }
        if (
            images and self.free() < LOW
        ):  # always in the report; on the panel only when the disk is short
            said = f"{len(gone)} could go" if gone else "none counted removable"
            what = f"{len(images)} Docker image{'s' if len(images) > 1 else ''} with no container: listed only, {said}"
            self.note("images", sorted(gone) + sorted(t for t, _, _ in images), what, 0)  # shared layers: no figure  # fmt: skip

    def _could_go(self, images: list[tuple[str, float, str]], listing: list[str]) -> tuple[list[str], str]:  # fmt: skip
        """(the tags the keep list leaves, ""), or ([], why nothing is counted)."""
        if not self.keep_file or not self.image_names:
            return [], "no keep list is set"
        keep = keep_list(Path(self.keep_file))
        if isinstance(keep, str):
            return [], keep
        running, commits, written = keep
        tags = {x.split("\t")[1].rpartition(":")[2] for x in listing if x.count("\t") == 3}
        if not running <= tags:
            return (
                [],
                "a release to keep is not among the images: the list and the tags do not match",
            )
        out = []
        for tag, built, _ in images:
            name, _, commit = tag.rpartition(":")
            if name not in self.image_names or not re.fullmatch(r"[0-9a-f]{40}", commit):
                continue
            # newer than the list: perhaps a candidate nobody has written down yet
            if commit not in commits and built < written and self.clock() - built >= IMAGE_OLD_S:
                out.append(tag)
        return sorted(out), ""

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
                    size = self._size(wt.path, disk_sweep.last_worked(wt.path))
                    if real:  # looked again right before: a process may have come in meanwhile
                        why = self._stays(wt, worktrees.listed(repo), self.busy())
                        if not why and self.paused():  # the last look before it goes
                            why = "paused"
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
            self.note("folders", names, what, freed if real else sum(o["bytes"] for o in out))
        return gone

    # 3
    def _rebuildable(self, used: set[str]) -> list[tuple[float, Path, Path]]:
        """(last worked in, the worktree, the cache folder), the longest idle first."""
        out = []
        for repo in self.repos:
            found = worktrees.listed(repo)
            linked = {(o.path / n).resolve(): o.path for o in found for n in CACHES if (o.path / n).is_symlink()}  # fmt: skip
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
                    elif not _only_ignored(wt.path, name):
                        self.kept.append({"path": str(cache), "why": "git does not ignore it, or tracks files in it"})  # fmt: skip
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
        freed = expected = 0
        for worked, wt, cache in self._rebuildable(used):
            if wt in gone:
                continue  # the whole folder goes
            if self.free() + (0 if real else expected) >= LOW:
                break
            size = self._size(cache, worked)
            if size < MIN_CACHE:
                self.kept.append({"path": str(cache), "why": f"would free only {size // 1024**2} MB"})  # fmt: skip
                continue
            paid = True
            if real:
                now_used = self.busy()
                if now_used is None or worktrees.in_use(wt, now_used) or self.clock() - disk_sweep.last_worked(wt) < IDLE_S:  # fmt: skip
                    self.kept.append({"path": str(cache), "why": "came into use"})
                    continue
                before = self.free()
                if self.paused():  # the last look before it goes
                    self.kept.append({"path": str(cache), "why": "paused"})
                    break
                shutil.rmtree(cache, ignore_errors=True)
                got = max(0, self.free() - before)
                freed, paid = freed + got, got * 2 >= size
            expected += size
            out.append({"path": str(cache), "bytes": size})
            if not paid:
                self.say(f"clearing {cache} freed less than half of what it should: no more caches this pass")  # fmt: skip
                break
        if out:
            names = [o["path"] for o in out]
            self.would["caches"] = out
            what = f"clear {len(out)} rebuildable cache{'s' if len(out) > 1 else ''} of idle work folders, oldest first"
            self.note("caches", names, what, freed if real else expected)


def _only_ignored(wt: Path, name: str) -> bool:
    """git ignores the folder and tracks nothing in it: removing it cannot lose a file of the repository."""
    tracked = worktrees.git(wt, "ls-files", "-z", "--", name)
    ignored = worktrees.git(wt, "check-ignore", "-q", "--", name)
    return tracked.returncode == 0 and not tracked.stdout and ignored.returncode == 0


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
    ap = argparse.ArgumentParser(prog="python -m scripts.resources_clean")
    ap.add_argument("--practice", action="store_true", help="change nothing, whatever the switches say")  # fmt: skip
    ap.add_argument("--biggest", action="store_true", help="list the ten biggest real holders, and do nothing else")  # fmt: skip
    args = ap.parse_args(argv)
    state, home = registry.state_dir(), Path.home()
    if args.biggest:
        found = biggest(home)
        (state / "clean-biggest.json").write_text(json.dumps({"at": _iso(time.time()), "biggest": found}, indent=1))  # fmt: skip
        for x in found:
            print(f"{x['bytes'] / 1024**3:6.1f} GB  {x['path']}")
        return 0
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
