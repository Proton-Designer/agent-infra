"""What would be lost with a folder that holds git repositories: the disk sweep asks before it removes one from a scratch folder.

Every repository inside counts: a clone, a worktree, a bare one, at any depth. What cannot be told is "stays". git is only read,
with a time limit, without the network: what a remote has is what this copy last saw of it. A remote that is a folder on this disk
is asked itself, and one that lies in the same scratch area saves nothing (it may go the same way)."""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Iterable
from pathlib import Path

from foundry.ship import worktrees

LIMIT_S = 60
# rebuilt from what is in git, when git ignores them
REBUILT = frozenset({"dist", "build", "target", ".mypy_cache", ".next", ".gradle"})
CANNOT = "cannot tell what is in it"


class Unknown(Exception):
    """git did not answer: then the folder stays."""


def _git(repo: Path, *args: str, may_fail: bool = False) -> str:
    # its own configuration must not start a program (fsmonitor) because somebody looks
    try:
        done = subprocess.run(
            ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", str(repo), *args],
            capture_output=True, encoding="utf-8", errors="replace", timeout=LIMIT_S, check=False, stdin=subprocess.DEVNULL,
        )  # fmt: skip
    except (OSError, subprocess.SubprocessError) as e:
        raise Unknown from e
    if done.returncode and not may_fail:
        raise Unknown
    return done.stdout.strip() if not done.returncode else ""


def repositories(entry: Path) -> list[Path]:
    """Every folder in `entry` that git calls a repository or a worktree; links are not followed (only the link would go)."""

    def stop(e: OSError) -> None:
        raise Unknown from e

    found = []
    if entry.is_symlink() or not entry.is_dir():
        return []
    for folder, names, files in os.walk(entry, onerror=stop, followlinks=False):
        if ".git" in names or ".git" in files:
            found.append(Path(folder))
            if ".git" in names:
                names.remove(".git")  # asked from the folder above it
        elif {"objects", "refs"} <= set(names) and "HEAD" in files:  # a bare one
            found.append(Path(folder))
            names.clear()
    return found


def _folder_of(url: str, repo: Path) -> Path | None:
    """The folder a remote's address means on this disk; None when it is another machine's."""
    if url.startswith("file://"):
        return Path(url.removeprefix("file://"))
    if "://" in url or re.match(r"[^/]+:", url):
        return None
    return repo / Path(url).expanduser()


def _inside(path: Path, area: Path) -> bool:
    return path.resolve().is_relative_to(area.resolve())


def _commits(repo: Path, entry: Path, area: Path, others: Iterable[Path]) -> str:
    """Is there a commit here that is nowhere else?"""
    if not _inside(
        Path(_git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")), entry
    ):
        # a worktree: its commits are in the repository outside, if a branch there has them
        here = _git(repo, "for-each-ref", "--count=1", "--contains=HEAD", may_fail=True)
        return "" if here else "a commit that no branch has"
    if _git(repo, "for-each-ref", "refs/stash"):
        return "stashed work"
    elsewhere, seen = [p for p in others if not _inside(p, area)], []
    for name in _git(repo, "remote").splitlines():
        folder = _folder_of(_git(repo, "remote", "get-url", name), repo)
        if folder is None:
            seen.append(f"--remotes={name}")
        elif not _inside(folder, area):
            elsewhere.append(folder)
    tips = set(
        _git(repo, "for-each-ref", "--format=%(objectname)", "refs/heads", "refs/tags").split()
    )
    tips |= {head} if (head := _git(repo, "rev-parse", "--verify", "--quiet", "HEAD", may_fail=True)) else set()  # fmt: skip
    for tip in sorted(tips):
        if not _git(repo, "rev-list", "-n1", tip, "--not", *seen):  # on a remote
            continue
        if not any(_git(o, "for-each-ref", "--count=1", f"--contains={tip}", may_fail=True) for o in elsewhere if o.is_dir()):  # fmt: skip
            return "commits that are nowhere else"
    return ""


def _why(repo: Path, entry: Path, area: Path, others: Iterable[Path]) -> str:
    admin = Path(_git(repo, "rev-parse", "--absolute-git-dir"))
    if any((admin / name).exists() for name in worktrees.UNFINISHED):
        return "git is in the middle of something (rebase, merge, bisect)"
    if (admin / "locked").exists():
        return "a locked worktree"
    for line in _git(repo, "worktree", "list", "--porcelain").splitlines():
        place = Path(line.removeprefix("worktree "))
        # a worktree's own repository outside does not go with it; a repository with worktrees outside would take their history
        if line.startswith("worktree ") and _inside(admin, entry) and not _inside(place, entry) and place.is_dir():  # fmt: skip
            return f"{place.name} is a worktree of it"
    if _git(repo, "rev-parse", "--is-bare-repository") != "true":
        if why := worktrees.changed_files(repo, REBUILT):
            return why
    return _commits(repo, entry, area, others)


def unsaved(entry: Path, area: Path, others: Iterable[Path] = ()) -> str:
    """Why `entry` must stay; "" when it holds no repository, or only ones with nothing of their own. `area`: what may be removed in
    the same pass, so that a copy in there saves nothing. `others`: repositories of this machine that are asked too."""
    try:
        for repo in repositories(entry):
            if why := _why(repo, entry, area, others):
                return f"{why} ({repo.name})"
    except (Unknown, OSError, ValueError):
        return CANNOT
    return ""
