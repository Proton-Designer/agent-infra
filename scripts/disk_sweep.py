#!/usr/bin/env python3
"""DISK-HYGIENE: remove what builds leave behind. Dry run unless --run; launchd runs it daily (com.agent-infra.disk-sweep).

    python scripts/disk_sweep.py [--run]

DISK-LEAK: `--leaks` (every 30 min, com.agent-infra.disk-sweep-leaks) only removes headless Edge's com.microsoft.edgemac.*
folders and pytest runs (not the newest 3) untouched for an hour, and tidies the agents' scratchpads (SCRATCH-SWEEP: build outputs, files older than
3 days, then oldest first down to 2 GB; never a file open in a process or changed within the hour, never git work that is nowhere else
(foundry/ship/unsaved.py); a scratchpad that stays over the cap is written to scratch_over.json for the supervisor to tell Ayman). With under 25 GB of disk free it also trims colima's disk, at most
once an hour: Docker's freed space comes back only that way (27 GB in one day, 31 Dec 2026), and a trim deletes nothing.

Removes, only when untouched for 24 h and used by no process: our folders in the user's temp directory (com.apple* apart),
pytest's numbered run folders in pytest-of-*, and task worktrees that are merged into main and clean (`git worktree
remove`, never --force). Also trims colima's disk and ends test processes (fake_claude.py) older than 6 h, each by its pid.
A temp folder holding a git checkout stays (a pytest run only when it holds a worktree of a repository outside it); a
member's base worktree is never removed. When it cannot tell what is in use (lsof fails), it removes no folder."""

from __future__ import annotations

import argparse
import contextlib
import getpass
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from foundry.ship import worktrees
from foundry.ship.unsaved import unsaved
from hub_teams.registry import state_dir

STALE_S = 24 * 3600
LEAK_S = (
    3600  # DISK-LEAK: headless Edge's unpack folders and pytest's runs are rubbish after an hour
)
KEEP_RUNS = 3  # ... except the newest pytest runs, which someone may still be reading
EDGE_PREFIX = "com.microsoft.edgemac."
ORPHAN_S = 6 * 3600
REPOS = (
    "dev/agent-infra",
    "dev/jarvis",
)  # under the home folder; their worktrees live in <repo>-wt


# SCRATCH-SWEEP: every agent session has /private/tmp/claude-<uid>/<project>/<session>/scratchpad; nothing ever cleaned them (one held 9.4 GB).
SCRATCH_DAYS = 3  # files older than this go
SCRATCH_CAP = 2 * 2**30  # a scratchpad is held to this, oldest first
SCRATCH_KEEP_S = 3600  # nothing modified in the last hour is touched
BUILD_DIRS = frozenset({"node_modules", ".venv", "__pycache__", "dist", "build", "target", ".pytest_cache", ".ruff_cache", ".pyright", ".mypy_cache", ".next", ".gradle"})  # fmt: skip
TRIM_BELOW = 25 * 2**30  # free disk under which the 30-minute pass trims too
TRIM_EVERY_S = 3600
TRIM_FILE = "disk_trim"  # its age says when the last trim was tried
OVER_FILE = "scratch_over.json"  # the supervisor reads it and tells Ayman
TRIM = ["colima", "ssh", "--", "sudo", "fstrim", "/var/lib/docker"]  # sudo inside the VM only


def _points_outside(dot_git: str, folder: str) -> bool:
    """Is this `.git` the link of a worktree whose repository lives outside `folder` (or cannot be told)?"""
    try:
        if os.path.isdir(dot_git):
            return False
        target = Path(dot_git).read_text().removeprefix("gitdir:").strip()
        real = (Path(dot_git).parent / target).resolve()
        return real.exists() and not real.is_relative_to(Path(folder).resolve())
    except (OSError, ValueError):
        return True


def idle(folder: Path, cutoff: float, throwaway: bool = False) -> int | None:
    """The folder's size in bytes when nothing in it changed since `cutoff`; None when something did, it cannot be read, or
    it holds a git checkout (`throwaway`, a pytest run: only a worktree of a repository outside it counts).
    A change of mtime OR ctime counts: a copy that keeps old mtimes is still new."""
    total, todo = 0, [str(folder)]
    try:
        st = folder.lstat()
        if max(st.st_mtime, st.st_ctime) > cutoff:
            return None
        while todo:
            with os.scandir(todo.pop()) as entries:
                for e in entries:
                    st = e.stat(follow_symlinks=False)
                    if max(st.st_mtime, st.st_ctime) > cutoff:
                        return None
                    if e.name == ".git" and (not throwaway or _points_outside(e.path, str(folder))):
                        return None
                    total += st.st_blocks * 512
                    if e.is_dir(follow_symlinks=False):
                        todo.append(e.path)
    except OSError:
        return None
    return total


def used_folders(busy: Iterable[str]) -> set[str]:
    return {str(p) for path in busy for p in (Path(path), *Path(path).parents)}


def our_dirs(root: Path, uid: int) -> list[Path]:
    """Real folders (no links) directly in `root` that belong to `uid`."""
    try:
        found = sorted(root.iterdir())
    except OSError:
        return []
    out = []
    for p in found:
        try:
            if not p.is_symlink() and p.is_dir() and p.lstat().st_uid == uid:
                out.append(p)
        except OSError:
            continue
    return out


def stale_temp(
    root: Path, busy: set[str], now: float, uid: int, leaks_only: bool = False
) -> list[tuple[Path, int]]:
    """Folders to remove. Edge's unpack folders and pytest runs (not the newest KEEP_RUNS) go after LEAK_S; the rest of ours
    after STALE_S (skipped when `leaks_only`, the frequent run)."""
    used = used_folders(busy)
    candidates: list[tuple[Path, bool, float]] = []  # (folder, a pytest run, idle seconds needed)
    for p in our_dirs(root, uid):
        if p.name.startswith("com.apple"):
            continue
        if p.name.startswith(EDGE_PREFIX):
            candidates.append((p, False, LEAK_S))
        elif p.name.startswith("pytest-of-"):
            # pytest's own folder stays; its runs go one by one, the newest few stay
            runs = sorted(our_dirs(p, uid), key=lambda r: r.lstat().st_mtime, reverse=True)
            candidates += [(run, True, LEAK_S) for run in runs[KEEP_RUNS:]]
        elif not leaks_only:
            candidates.append((p, False, STALE_S))
    out = []
    for p, throwaway, need in candidates:
        if str(p.resolve()) in used or str(p) in used:
            continue
        size = idle(p, now - need, throwaway)
        # an empty folder frees nothing, and macOS services keep empty ones here
        if size is not None and any(p.iterdir()):
            out.append((p, size))
    return out


def scratchpads(root: Path, uid: int) -> list[Path]:
    """<root>/<project>/<session>/scratchpad folders that are real folders of `uid` (no links)."""
    out = []
    for proj in our_dirs(root, uid):
        for sess in our_dirs(proj, uid):
            sp = sess / "scratchpad"
            try:
                if sp.is_dir() and not sp.is_symlink() and sp.lstat().st_uid == uid:
                    out.append(sp)
            except OSError:
                continue
    return out


def _changed(st: os.stat_result) -> float:
    """When a file last changed: mtime or ctime, whichever is later (a copy that keeps old mtimes is still new). Reads do not count."""
    return max(st.st_mtime, st.st_ctime)


class Unit:
    """A top-level entry of a scratchpad (a file, a link, or a whole folder tree): the only thing ever removed. Never single files out of
    a tree, which would leave a live node_modules or profile half deleted (reading a file does not touch its mtime)."""

    def __init__(self, path: Path, used: set[str]):
        self.path, self.newest, self.size, self.open = path, 0.0, 0, False
        try:
            st = path.lstat()
        except OSError:
            self.open = True  # cannot tell: leave it
            return
        self.newest, self.size = _changed(st), st.st_blocks * 512
        self.open = str(path) in used
        if path.is_dir() and not path.is_symlink():
            for dirpath, dirnames, names in os.walk(path, followlinks=False):
                for n in [*dirnames, *names]:
                    f = Path(dirpath, n)
                    try:
                        fs = f.lstat()
                    except OSError:
                        continue
                    self.newest = max(self.newest, _changed(fs))
                    if n in names:
                        self.size += fs.st_blocks * 512


def session_ended(
    sp: Path, units: list[Unit], busy: set[str], now: float, transcripts: Iterable[Path] = ()
) -> bool:
    """No process stands in or has a file open in the pad, and neither the pad nor the session's transcript (looked for under every
    Claude account of this machine) changed for a day."""
    root = str(sp)
    if any(b == root or b.startswith(root + "/") for b in busy):
        return False
    last = max((u.newest for u in units), default=0.0)
    for transcript in transcripts:
        with contextlib.suppress(OSError):
            last = max(last, transcript.stat().st_mtime)
    return now - last >= 86400


def build_dirs(unit: Unit) -> list[Path]:
    """The outermost build-output folders inside a unit (or the unit itself when it is one)."""
    if unit.path.name in BUILD_DIRS and unit.path.is_dir() and not unit.path.is_symlink():
        return [unit.path]
    found: list[Path] = []
    if unit.path.is_dir() and not unit.path.is_symlink():
        for dirpath, dirnames, _names in os.walk(unit.path, followlinks=False):
            for d in list(dirnames):
                if d in BUILD_DIRS:
                    found.append(Path(dirpath, d))
                    dirnames.remove(d)  # outermost only
    return found


def scratch_plan(
    sp: Path,
    busy: set[str],
    now: float,
    transcripts: Iterable[Path],
    kept: Callable[[Path], str],
) -> tuple[list[tuple[Path, int, str]], int]:
    """(things to remove as (path, bytes, why), bytes that stay). Only whole units go: a top-level entry whose NEWEST file is older than
    SCRATCH_DAYS ("older than N days"), the oldest such units while the pad is over SCRATCH_CAP ("over the cap"), and, once the session has
    ended (session_ended), whole build-output folders inside the rest ("build output of an ended session"). A unit with a file open in a
    process, or anything changed within SCRATCH_KEEP_S, is never touched, nor is anything of it, nor is one that `kept` gives a reason
    for (git work that is nowhere else), also over the cap."""
    used = used_folders(busy)
    try:
        names = sorted(os.listdir(sp))
    except OSError:
        return [], 0
    units = [Unit(sp / n, used) for n in names]
    ended = session_ended(sp, units, busy, now, transcripts)
    reasons: dict[Path, str] = {}

    def has_work(u: Unit) -> bool:
        """Asked only about what would go now, and once: it costs a few git calls."""
        if u.path not in reasons:
            reasons[u.path] = kept(u.path)
        return bool(reasons[u.path])

    def stays(u: Unit) -> bool:
        return u.open or now - u.newest < SCRATCH_KEEP_S or has_work(u)

    out: list[tuple[Path, int, str]] = []
    rest: list[Unit] = []
    for u in units:
        if now - u.newest > SCRATCH_DAYS * 86400 and not stays(u):
            out.append((u.path, u.size, f"older than {SCRATCH_DAYS} days"))
        else:
            rest.append(u)
    left = sum(u.size for u in rest)
    for u in sorted(rest, key=lambda u: u.newest):  # oldest first
        if left <= SCRATCH_CAP:
            break
        if stays(u):
            continue
        out.append((u.path, u.size, "over the cap"))
        left -= u.size
    gone = {p for p, _, _ in out}
    if ended:
        for u in rest:
            if u.path in gone or u.open:
                continue
            found = build_dirs(u)
            if found and has_work(u):
                continue
            for d in found:
                inner = Unit(d, used)
                if not inner.open and now - inner.newest >= SCRATCH_KEEP_S:
                    out.append((d, inner.size, "build output of an ended session"))
                    left -= inner.size
    return out, left


def remove_unit(path: Path) -> bool:
    """Delete a file, a link (never what it points to) or a whole folder tree. True when it is gone."""
    try:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink()
    except OSError:
        pass
    return not os.path.lexists(path)


def sweep_scratchpads(
    root: Path | None,
    busy: set[str],
    now: float,
    uid: int,
    run_for_real: bool,
    say: Callable[[str], None],
    over_file: Path | None = None,
    claude_home: Path | None = None,
    repos: Iterable[Path] = (),
) -> dict[str, dict[str, float]]:
    """Tidy every scratchpad of `uid`; the ones still over the cap afterwards (open or fresh data) are returned and, in a real run,
    written to `over_file` for the supervisor to report. Returns {path: {"bytes", "cap"}}."""
    verb = "removed" if run_for_real else "would remove"
    homes = [claude_home] if claude_home else [p for p in Path.home().glob(".claude*") if p.is_dir()]  # fmt: skip
    over: dict[str, dict[str, float]] = {}
    for sp in scratchpads(root, uid) if root else []:
        talk = Path("projects") / sp.parent.parent.name / f"{sp.parent.name}.jsonl"

        def kept(entry: Path) -> str:
            why = unsaved(entry, root or entry, repos)
            if why:
                say(f"scratch {entry}: kept, {why}")
            return why

        plan, left = scratch_plan(sp, busy, now, [h / talk for h in homes], kept)
        gone = 0
        by_why: dict[str, int] = {}
        for f, size, why in plan:
            if run_for_real and not remove_unit(f):
                left += size
                continue
            say(f"scratch {f}: {verb} ({size / 2**20:.1f} MiB, {why})")
            gone += size
            by_why[why] = by_why.get(why, 0) + size
        if plan and gone:
            parts = ", ".join(f"{k} {v / 2**20:.0f} MiB" for k, v in by_why.items())
            say(f"scratch {sp}: {verb} {len(plan)} entries, {gone / 2**20:.0f} MiB ({parts}); {left / 2**20:.0f} MiB stay")  # fmt: skip
        if left > SCRATCH_CAP:
            over[str(sp)] = {"bytes": left, "cap": SCRATCH_CAP}
            say(
                f"scratch {sp}: still {left / 2**30:.1f} GiB, over the {SCRATCH_CAP / 2**30:.0f} GiB cap (open or fresh files)"
            )
    if run_for_real and over_file is not None:
        try:
            if over:
                over_file.parent.mkdir(parents=True, exist_ok=True)
                over_file.write_text(json.dumps({"at": now, "over": over}))
            else:
                over_file.unlink(missing_ok=True)
        except OSError as e:
            say(f"could not write {over_file}: {e}")
    return over


def last_worked(wt: Path) -> float:
    """When the worktree was last worked in: its folder, and git's HEAD, index and reflog for it."""
    admin = Path(worktrees.git(wt, "rev-parse", "--absolute-git-dir").stdout.strip())
    times = [wt.stat().st_mtime]
    for p in (admin / "HEAD", admin / "index", admin / "logs" / "HEAD"):
        if p.exists():
            times.append(p.stat().st_mtime)
    return max(times)


def stale_worktrees(repo: Path, busy: set[str], now: float) -> list[tuple[worktrees.Worktree, str]]:
    """(worktree, why it stays or "") for every worktree of `repo` that is merged into main and idle for a day."""
    found = worktrees.listed(repo)
    out = []
    for wt in found:
        if wt.branch == "main" or not wt.path.is_dir():
            continue
        if worktrees.git(repo, "merge-base", "--is-ancestor", wt.head, "main").returncode:
            continue
        if now - last_worked(wt.path) < STALE_S:
            continue
        out.append((wt, worktrees.kept_because(wt, found, busy)))
    return out


def _age_s(etime: str) -> int:
    """ps etime, [[dd-]hh:]mm:ss, in seconds."""
    days, _, clock = etime.rpartition("-")
    seconds = 0
    for part in clock.split(":"):
        seconds = seconds * 60 + int(part)
    return int(days or 0) * 86400 + seconds


def old_fakes(ps_text: str, uid: int) -> list[int]:
    """Pids of our python processes running a fake_claude.py for more than 6 h. A command that only mentions the file is
    not one. Input: `ps -axo uid=,pid=,etime=,args=`."""
    out = []
    for line in ps_text.splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[0] != str(uid):
            continue
        program, script = os.path.basename(parts[3]).lower(), os.path.basename(parts[4])
        if program.startswith("python") and script == "fake_claude.py" and _age_s(parts[2]) > ORPHAN_S:  # fmt: skip
            out.append(int(parts[1]))
    return out


def _run(args: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(args, capture_output=True, encoding="utf-8", errors="replace", timeout=900, check=False)  # fmt: skip
    except (OSError, subprocess.SubprocessError) as e:
        return subprocess.CompletedProcess(args, 127, "", str(e))


def trim_colima(
    run_for_real: bool,
    say: Callable[[str], None],
    command: Callable[[list[str]], subprocess.CompletedProcess[str]] = _run,
) -> bool:
    """Give the space Docker no longer uses back to the disk (fstrim inside Colima; it deletes nothing). False when Colima is
    not running or the trim failed. Used here once a day and by the resource manager when the disk is low."""
    if command(["colima", "status"]).returncode != 0:
        return False
    if not run_for_real:
        say("would run: " + " ".join(TRIM))
        return True
    done = command(TRIM)
    say("trimmed the colima disk" if done.returncode == 0 else f"fstrim failed: {done.stderr.strip()[:200]}")  # fmt: skip
    return done.returncode == 0


def trim_when_low(
    run_for_real: bool,
    say: Callable[[str], None],
    command: Callable[[list[str]], subprocess.CompletedProcess[str]],
    free: int,
    last: Path,
    now: float,
) -> None:
    """The daily trim, earlier: when the disk is short and none was tried within the hour."""
    if free >= TRIM_BELOW or (last.exists() and 0 <= now - last.stat().st_mtime < TRIM_EVERY_S):
        return
    if run_for_real:
        try:  # before the trim: one that fails or hangs is not tried again on every pass
            last.parent.mkdir(parents=True, exist_ok=True)
            last.touch()
            os.utime(last, (now, now))
        except OSError as e:
            say(f"no trim: could not note when it was tried: {e}")
            return
    say(f"disk low: {free / 2**30:.1f} GiB free")
    trim_colima(run_for_real, say, command)


def sweep(
    run_for_real: bool,
    temp_root: Path | None,
    repos: list[Path],
    say: Callable[[str], None] = print,
    busy: Callable[[], set[str] | None] = worktrees.busy_paths,
    command: Callable[[list[str]], subprocess.CompletedProcess[str]] = _run,
    kill: Callable[[int, int], None] = os.kill,
    now: float | None = None,
    uid: int | None = None,
    full: bool = True,
    scratch_root: Path | None = None,
    over_file: Path | None = None,
    free: Callable[[], int] | None = None,
    trim_file: Path | None = None,
) -> None:
    now = time.time() if now is None else now
    uid = os.getuid() if uid is None else uid
    verb = "removed" if run_for_real else "would remove"
    known = busy()
    open_paths = None if known is None else worktrees.both_spellings(known)
    if open_paths is None:
        say("cannot tell what is in use (lsof failed): no folder is touched")
    else:
        freed = count = 0
        for path, size in (
            stale_temp(temp_root, open_paths, now, uid, not full) if temp_root else []
        ):
            if run_for_real:
                shutil.rmtree(path, ignore_errors=True)
                if path.exists():
                    say(f"could not remove all of temp {path}")
                    continue
            say(f"{verb} temp {path} ({size / 2**20:.0f} MiB)")
            freed, count = freed + size, count + 1
        say(f"temp: {verb} {count} folders, {freed / 2**30:.1f} GiB")
        sweep_scratchpads(
            scratch_root, open_paths, now, uid, run_for_real, say, over_file, repos=repos
        )
        for repo in repos if full else []:
            for wt, why in stale_worktrees(repo, open_paths, now):
                if not why and run_for_real:
                    why = worktrees.remove(repo, wt)
                say(f"kept worktree {wt.path}: {why}" if why else f"{verb} worktree {wt.path}")
    if not full:
        if free and trim_file:
            trim_when_low(run_for_real, say, command, free(), trim_file, now)
        return
    trim_colima(run_for_real, say, command)
    listing = ["ps", "-axww", "-o", "uid=,pid=,etime=,args="]
    for pid in old_fakes(command(listing).stdout, uid):
        if run_for_real:
            if pid not in old_fakes(command(listing).stdout, uid):  # still that process
                continue
            try:
                kill(pid, signal.SIGTERM)
            except OSError as e:
                say(f"could not end test process {pid}: {e}")
                continue
        say(f"{'ended' if run_for_real else 'would end'} old test process {pid}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="remove what builds leave behind")
    ap.add_argument("--run", action="store_true", help="really remove (default: only list)")
    ap.add_argument(
        "--leaks",
        action="store_true",
        help="only the quick sweep of Edge and pytest leftovers (every 30 min)",
    )
    args = ap.parse_args(argv)
    # the system's own answer, never $TMPDIR: a wrong variable must not point a delete at a home folder
    told = _run(["/usr/bin/getconf", "DARWIN_USER_TEMP_DIR"]).stdout.strip()
    temp_root = Path(told).resolve() if "/var/folders/" in told else None
    home = Path.home()
    print(f"disk sweep, {'real run' if args.run else 'dry run: nothing is changed'}, {getpass.getuser()}, {time.strftime('%F %T')}")  # fmt: skip
    scratch = Path(f"/private/tmp/claude-{os.getuid()}")
    sweep(
        args.run,
        temp_root,
        [home / r for r in REPOS if (home / r / ".git").is_dir()],
        full=not args.leaks,
        scratch_root=scratch if scratch.is_dir() else None,
        over_file=state_dir() / OVER_FILE,
        free=lambda: shutil.disk_usage(home).free,
        trim_file=state_dir() / TRIM_FILE,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
