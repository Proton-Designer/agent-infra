"""Which task worktrees may go, and removing them with `git worktree remove` (never --force). Used by `ship` after a merge
and by the daily disk sweep (scripts/disk_sweep.py). Only a folder under `<repo>-wt/` is ever a candidate: the main checkout
and the deploy checkout are not there, and a member's own base worktree (eng1, lead, ...) is never removed.
`git worktree remove` also deletes ignored files, so a worktree holding an ignored file
that is not a known cache is kept."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

# a member's own base worktree, by folder name: never removed, however clean, merged or idle
BASE = re.compile(r"(?:eng|lead|manager|mgr|qa)[-_]?\d*", re.I)
# the repo's or the user's configuration must not hide anything from the dirty check (nor from git's own, on remove)
SEE_ALL = ("-c", "status.showUntrackedFiles=all")
# what may be lost with a worktree: caches, its own virtualenv, the hub's per-worktree card binding
# work git has stopped in the middle of: the folder looks clean and its state would go with it
UNFINISHED = ("rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG")  # fmt: skip
LOOK_S = 120
JUNK = {".venv", "__pycache__", ".pytest_cache", ".ruff_cache", ".pyright", ".DS_Store", ".agent-team", "node_modules"}  # fmt: skip


@dataclass(frozen=True)
class Worktree:
    path: Path
    head: str
    branch: str  # "" when detached
    locked: bool


def git(repo: Path, *args: str, limit: float | None = None) -> subprocess.CompletedProcess[str]:
    """`limit`: seconds; over it is a failure like any other. A look starts no program that the repository's settings name (fsmonitor)."""
    command = ["git", "-c", "core.fsmonitor=false", "-C", str(repo), *args]
    try:
        return subprocess.run(command, capture_output=True, text=True, check=False, timeout=limit)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(command, 124, "", "git took too long")


def listed(repo: Path) -> list[Worktree]:
    """The linked worktrees of `repo` that sit under `<main checkout>-wt/`."""
    done = git(repo, "worktree", "list", "--porcelain")
    if done.returncode:
        return []
    blocks: list[dict[str, str]] = []
    for block in filter(None, done.stdout.split("\n\n")):
        fields: dict[str, str] = {}
        for line in block.splitlines():
            key, _, value = line.partition(" ")
            fields[key] = value
        blocks.append(fields)
    if not blocks:
        return []
    home = Path(blocks[0]["worktree"] + "-wt").resolve()
    return [
        Worktree(
            Path(b["worktree"]),
            b.get("HEAD", ""),
            b.get("branch", "").removeprefix("refs/heads/"),
            "locked" in b,
        )
        for b in blocks[1:]
        if Path(b["worktree"]).resolve().parent == home
    ]


# what lsof writes behind the path of a socket on Linux: " type=STREAM" (and a state in brackets, should one follow it)
LINUX_SOCKET = re.compile(r" type=[A-Z]+(?: \([A-Z]+\))?$")


def busy_paths() -> set[str] | None:
    """Every file or folder a process of this user has open or stands in; None when that cannot be known."""
    # macOS keeps it in /usr/sbin, which launchd jobs leave off PATH; elsewhere it is where PATH says
    lsof = "/usr/sbin/lsof" if Path("/usr/sbin/lsof").exists() else shutil.which("lsof")
    if not lsof:
        return None
    try:
        done = subprocess.run(
            [lsof, "-w", "-n", "-P", "-u", str(os.getuid()), "-Fnt"],
            capture_output=True, encoding="utf-8", errors="replace", timeout=120, check=False,
        )  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return None
    found, kind = set(), ""
    for line in done.stdout.splitlines():
        if line[:1] in ("p", "f"):  # the next process, its next entry
            kind = ""
        elif line[:1] == "t":
            kind = line[1:]
        elif line.startswith("n/"):
            found.add(line[1:])
            if (
                kind == "unix"
            ):  # kept as it stands too: a Mac adds nothing, there it is the real name
                found.add(LINUX_SOCKET.sub("", line[1:]))
    return both_spellings(found) or None


def both_spellings(busy: set[str]) -> set[str]:
    """A path as the process named it AND as it resolves: lsof names a socket by the path it was bound with (/var/folders/...), a
    folder that is looked at is /private/var/folders/... . Compared in one spelling only, a folder in use reads as unused."""
    out = set(busy)
    for path in busy:
        out.add(os.path.realpath(path))
        if path.startswith(("/private/var/", "/private/tmp/")):  # macOS: /var and /tmp lead there
            out.add(path.removeprefix("/private"))
    return out


def in_use(folder: Path, busy: set[str]) -> bool:
    roots = {str(folder), str(folder.resolve())}
    return any(p == r or p.startswith(r + "/") for p in busy for r in roots)


def kept_because(wt: Worktree, others: list[Worktree], busy: set[str] | None) -> str:
    """Why this worktree must stay; "" when removing it loses nothing."""
    if BASE.fullmatch(wt.path.name):
        return "a member's base worktree"
    if wt.locked:
        return "locked"
    if not wt.path.is_dir():
        return "its folder is missing"
    if busy is None:
        return "cannot tell whether a process uses it"
    if in_use(wt.path, busy):
        return "a process uses it"
    admin = git(wt.path, "rev-parse", "--absolute-git-dir")
    if admin.returncode:
        return "git status failed"
    if any((Path(admin.stdout.strip()) / name).exists() for name in UNFINISHED):
        return "git is in the middle of something here (rebase, merge, bisect)"
    mine = wt.path.resolve()
    for other in others:
        link = other.path / ".venv"
        if other.path != wt.path and link.is_symlink() and link.resolve().is_relative_to(mine):
            return f"{other.path.name} uses its .venv"
    return changed_files(wt.path)


def changed_files(path: Path, rebuilt: frozenset[str] = frozenset()) -> str:
    """What is not in a commit here, "" when there is nothing. `rebuilt`: more names that count as a cache when git ignores them."""
    # no optional locks: looking must not rewrite the index, whose age says when the worktree was last worked in
    flags = git(path, "ls-files", "-v", "-z", limit=LOOK_S)
    # a lower-case tag (assume-unchanged) or S (skip-worktree): git would not report a change to that file
    if flags.returncode or any(
        e and (e[0].islower() or e[0] == "S") for e in flags.stdout.split("\0")
    ):
        return "files git is told not to look at"
    done = git(
        path, *SEE_ALL, "--no-optional-locks", "status", "--porcelain", "--ignored",
        "--untracked-files=all", "--ignore-submodules=none", "-z", limit=LOOK_S,
    )  # fmt: skip
    if done.returncode:
        return "git status failed"
    for entry in filter(None, done.stdout.split("\0")):
        mark, name = entry[:2], entry[3:].rstrip("/")
        if mark == "??" and name == ".venv" and (path / name).is_symlink():
            continue  # the link to a shared virtualenv: .gitignore's `.venv/` does not match a link
        if mark != "!!":
            return "uncommitted or untracked files"
        parts = name.split("/")
        if not ((JUNK | rebuilt) & set(parts) or name.endswith(".pyc")):
            return f"an ignored file that is not a cache: {name[:80]}"
    return ""


def remove(repo: Path, wt: Worktree) -> str:
    """`git worktree remove`, no --force. "" when done, else git's reason (the worktree is left as it was)."""
    link = wt.path / ".venv"
    target = os.readlink(link) if link.is_symlink() else None
    if target is not None:
        link.unlink()
    done = git(repo, *SEE_ALL, "worktree", "remove", str(wt.path))
    if done.returncode == 0:
        return ""
    if target is not None and wt.path.is_dir():
        os.symlink(target, link)
    return done.stderr.strip()[:200] or "git worktree remove failed"
