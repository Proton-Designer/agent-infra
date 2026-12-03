#!/usr/bin/env python3
"""DISK-HYGIENE: remove what builds leave behind. Dry run unless --run; launchd runs it daily (com.agent-infra.disk-sweep).

    python scripts/disk_sweep.py [--run]

DISK-LEAK: `--leaks` (every 30 min, com.agent-infra.disk-sweep-leaks) only removes headless Edge's com.microsoft.edgemac.*
folders and pytest runs (not the newest 3) untouched for an hour.

Removes, only when untouched for 24 h and used by no process: our folders in the user's temp directory (com.apple* apart),
pytest's numbered run folders in pytest-of-*, and task worktrees that are merged into main and clean (`git worktree
remove`, never --force). Also trims colima's disk and ends test processes (fake_claude.py) older than 6 h, each by its pid.
A temp folder holding a git checkout stays (a pytest run only when it holds a worktree of a repository outside it); a
member's base worktree is never removed. When it cannot tell what is in use (lsof fails), it removes no folder."""

from __future__ import annotations

import argparse
import getpass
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
) -> None:
    now = time.time() if now is None else now
    uid = os.getuid() if uid is None else uid
    verb = "removed" if run_for_real else "would remove"
    open_paths = busy()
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
        for repo in repos if full else []:
            for wt, why in stale_worktrees(repo, open_paths, now):
                if not why and run_for_real:
                    why = worktrees.remove(repo, wt)
                say(f"kept worktree {wt.path}: {why}" if why else f"{verb} worktree {wt.path}")
    if not full:
        return
    if command(["colima", "status"]).returncode == 0:
        trim = ["colima", "ssh", "--", "sudo", "fstrim", "/var/lib/docker"]
        if not run_for_real:
            say("would run: " + " ".join(trim))
        else:
            done = command(trim)
            say("trimmed the colima disk" if done.returncode == 0 else f"fstrim failed: {done.stderr.strip()[:200]}")  # fmt: skip
    listing = ["ps", "-axo", "uid=,pid=,etime=,args="]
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
    sweep(
        args.run,
        temp_root,
        [home / r for r in REPOS if (home / r / ".git").is_dir()],
        full=not args.leaks,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
