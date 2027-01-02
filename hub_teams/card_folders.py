"""CARD FOLDERS (item 44), the host's half: one git worktree and branch per started card, beside the team's repository.

    make(home, card)  ->  <repository>-wt/card-<tail> on branch card/<tail>, from what the repository has checked out
    look(home, card)  ->  what changed in it since then
    drop(home, card)  ->  removed, unless anything in it could be lost: then it stays and says what

The hub only names a card. Every path and branch is worked out here from that id, so nothing the hub sends is ever a path.
Never --force: git's own refusals stand behind the checks below."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

CARD_ID = re.compile(r"^[0-9A-Za-z_-]{8,40}$")
TAIL = 10
FILES_MAX = 100
NAMED = 5
GITHUB = re.compile(
    r"^(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)([\w.-]+/[\w.-]+?)(?:\.git)?/?$"
)
TIMEOUT_S = 60
# ignored by git and made again by the tools that made them: losing them loses nothing
REGENERABLE = {
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    "node_modules",
    ".venv",
}


class GitFailed(Exception):
    """A git command refused; the text is its own first line."""


def _git(folder: Path, *args: str) -> str:
    try:
        got = subprocess.run(  # noqa: S603 (fixed program, arguments are a list)
            ["git", "-c", "core.quotepath=false", "-C", str(folder), *args],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise GitFailed(type(e).__name__) from None
    if got.returncode != 0:
        lines = (got.stderr or got.stdout).strip().splitlines()
        raise GitFailed(lines[0][:200] if lines else f"git ended with {got.returncode}")
    return got.stdout


def names(home: Path, card: str) -> tuple[Path, Path, str]:
    """(the repository, the card's folder, its branch)."""
    if not CARD_ID.match(card):
        raise GitFailed("not a card id")
    top = Path(_git(home, "rev-parse", "--show-toplevel").strip())
    tail = card[-TAIL:].lower()
    return top, top.parent / f"{top.name}-wt" / f"card-{tail}", f"card/{tail}"


def make(home: Path, card: str) -> dict[str, Any]:
    top, path, branch = names(home, card)
    base = _git(top, "rev-parse", "HEAD").strip()
    if not path.exists():
        _git(top, "worktree", "prune")
        has = _git(top, "branch", "--list", branch).strip()
        _git(top, "worktree", "add", str(path), *([branch] if has else ["-b", branch, base]))
    return {"path": str(path), "branch": branch, "base": base, "tip": base, "files": [], "more": 0}


def commits(path: Path, branch: str, base: str) -> dict[str, Any]:
    """The card's commits: how many, and where they can be read. A link only to what is on GitHub; an origin with
    anything else in it (a key before the host) is no link, so none of it is ever passed on."""
    out: dict[str, Any] = {"commits": int(_git(path, "rev-list", "--count", f"{base}..HEAD")), "unpushed": 0, "url": ""}  # fmt: skip
    if not out["commits"]:
        return out
    try:
        origin = GITHUB.match(_git(path, "remote", "get-url", "origin").strip())
        ref = f"refs/remotes/origin/{branch}"
        pushed = _git(path, "rev-parse", "--verify", "-q", ref).strip()
    except GitFailed:
        return out  # no origin, or this branch was never pushed
    # only when GitHub has one of the card's commits: pushed at its base, the comparison would be an empty page
    if origin and int(_git(path, "rev-list", "--count", f"{base}..{pushed}")):
        out["url"] = f"https://github.com/{origin[1]}/compare/{base}...{pushed}"
        out["unpushed"] = int(_git(path, "rev-list", "--count", f"{pushed}..HEAD"))
    return out


def look(home: Path, card: str, base: str) -> dict[str, Any]:
    _top, path, branch = names(home, card)
    if not path.is_dir():
        return {"path": str(path), "branch": branch, "gone": True}
    if not CARD_ID.match(base):
        raise GitFailed("no commit to compare with")
    changed = [line.replace("\t", " ") for line in _git(path, "diff", "--name-status", base).splitlines()]  # fmt: skip
    changed += [f"? {f}" for f in _git(path, "ls-files", "--others", "--exclude-standard").splitlines()]  # fmt: skip
    return {
        "path": str(path),
        "branch": branch,
        "base": base,
        "tip": _git(path, "rev-parse", "HEAD").strip(),
        "files": [line[:200] for line in changed[:FILES_MAX]],
        "more": max(0, len(changed) - FILES_MAX),
        **commits(path, branch, base),
    }


def _some(lines: list[str]) -> str:
    more = f" and {len(lines) - NAMED} more" if len(lines) > NAMED else ""
    return ", ".join(line[:80] for line in lines[:NAMED]) + more


def would_lose(top: Path, path: Path, branch: str) -> str:
    """What removing the folder could lose, in words; "" when nothing."""
    if unsaved := [line[3:] for line in _git(path, "status", "--porcelain").splitlines()]:
        return f"unsaved changes: {_some(unsaved)}"
    ignored = [
        f
        for f in _git(
            path, "ls-files", "--others", "--ignored", "--exclude-standard", "--directory"
        ).splitlines()  # fmt: skip
        if not set(Path(f).parts) & REGENERABLE and not (path / f.rstrip("/")).is_symlink()
    ]
    if ignored:  # git removes these without a word
        return f"files git ignores: {_some(ignored)}"
    here = _git(top, "rev-parse", "HEAD").strip()
    tips = ["HEAD", *([branch] if _git(top, "branch", "--list", branch).strip() else [])]
    only_here = _git(path, "rev-list", *tips, "--not", "--remotes", here).splitlines()
    if only_here:
        return f"{len(only_here)} commits neither pushed nor merged (branch {branch})"
    return ""


def drop(home: Path, card: str) -> dict[str, Any]:
    top, path, branch = names(home, card)
    out = {"path": str(path), "branch": branch}
    if not path.is_dir():
        return {**out, "gone": True, "kept": ""}
    if kept := would_lose(top, path, branch):
        return {**out, "kept": kept}
    _git(top, "worktree", "remove", str(path))
    try:
        _git(top, "branch", "-d", branch)
    except GitFailed:
        pass  # a branch left behind loses nothing
    return {**out, "gone": True, "kept": ""}


def carry_out(home: Path, orders: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """(card, what was seen) for every order; one that fails says why and the others still go."""
    done: list[tuple[str, dict[str, Any]]] = []
    for verb in ("make", "look", "drop"):
        for order in orders.get(verb) or []:
            card = str(order.get("card") or "")
            try:
                if verb == "make":
                    seen = make(home, card)
                elif verb == "look":
                    seen = look(home, card, str(order.get("base") or ""))
                else:
                    seen = drop(home, card)
            except GitFailed as e:
                seen = {"error": str(e)}
            done.append((card, seen))
    return done
