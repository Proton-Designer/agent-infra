"""PIPELINE-DERIVE: does a card's APPROVE still cover what is on its branch? One answer, for everything that relies on it
(completion by git, the merge gate, derive).

An APPROVE covers exactly the commit that was reviewed. The card's tip is its newest bound branch as git has it now (the last
tip seen when the branch is gone), so a commit the hub was never told about counts: a merge commit, a rebase, a commit made
without a token or while the hub was down. Only a commit with the very same tree carries the APPROVE over; a rebase does not.

git runs only in a repository the hub itself knows (truth.repos): the path on a binding is what a client reported. A branch in any
other repository cannot be checked, so its APPROVE does not stand (logged)."""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
from dataclasses import dataclass

from hub.db.conn import Database

TIMEOUT_S = 10
log = logging.getLogger("hub.approval")


def _git(repo: str, *args: str) -> str:
    try:
        out = subprocess.run(
            ["git", "-C", repo, *args], capture_output=True, text=True, timeout=TIMEOUT_S, check=False
        )  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""


def _ok(repo: str, *args: str) -> bool:
    try:
        return subprocess.run(["git", "-C", repo, *args], capture_output=True, timeout=TIMEOUT_S, check=False).returncode == 0  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return False


async def newest(db: Database, task_id: str) -> tuple[str, str, bool]:
    """(repo, tip, checked) of the card's newest bound branch; ("", "", True) when it has none. Not checked: the hub does not
    know that repository, so no git ran there and the tip is only the last one it was told."""
    from hub.teams import truth  # truth reads verdicts through hygiene, which reads this

    r = await db.fetchone(
        "SELECT repo, branch, tip FROM card_branches WHERE task_id=? ORDER BY updated_at DESC, rowid DESC LIMIT 1",
        (task_id,),
    )
    if r is None:
        return "", "", True
    known = await truth.repos(db)
    repo = await asyncio.to_thread(os.path.realpath, r["repo"])
    if repo not in known:
        log.warning(
            "approval: repository not known to the hub", extra={"task": task_id, "repo": repo}
        )
        return repo, r["tip"], False
    live = await asyncio.to_thread(
        _git, repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{r['branch']}"
    )
    return repo, live or r["tip"], True


async def current_tip(db: Database, task_id: str) -> str:
    return (await newest(db, task_id))[1]


async def _covers(db: Database, task_id: str, verdicts: dict[str, str | None]) -> bool:
    """True when this reviewer's verdict now ("" in `verdicts`, which holds what they said per commit) is APPROVE and it covers the card's
    current tip (a card with no branch: APPROVE is enough)."""
    approved = [sha for sha, verdict in verdicts.items() if sha and verdict == "APPROVE"]
    if verdicts.get("") is None and approved and "" in verdicts:
        # the card's tip moved after an APPROVE (a second branch, a copy), so its current-state verdict was cleared: it still stands
        # when that tip is by now on trunk as the very change an approved commit carried (CARD-TRUTH C7)
        repo, tip, checked = await newest(db, task_id)
        return bool(tip and checked and await _landed_copy(repo, tip, approved))
    if verdicts.get("") != "APPROVE":
        return False
    repo, tip, checked = await newest(db, task_id)
    if not tip:
        return True
    if not checked:
        return False
    if any(tip.startswith(sha) for sha in approved):
        return True
    tree = await asyncio.to_thread(
        _git, repo, "rev-parse", "--verify", "--quiet", f"{tip}^{{tree}}"
    )
    for sha in approved:
        same = await asyncio.to_thread(
            _git, repo, "rev-parse", "--verify", "--quiet", f"{sha}^{{tree}}"
        )
        if tree and same == tree:
            return True
    return await _landed_copy(repo, tip, approved)


def _patch_id(repo: str, commit: str) -> str:
    """The patch-id of one commit (what `git cherry` compares): "" for a merge, an empty commit or anything git cannot read."""
    try:
        diff = subprocess.run(
            ["git", "-C", repo, "diff-tree", "-p", "--no-commit-id", "-r", commit],
            capture_output=True, timeout=TIMEOUT_S, check=False,
        )  # fmt: skip
        if diff.returncode != 0 or not diff.stdout:
            return ""
        out = subprocess.run(
            ["git", "-C", repo, "patch-id", "--stable"], input=diff.stdout, capture_output=True, timeout=TIMEOUT_S, check=False
        )  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout.split(b" ", 1)[0].decode() if out.returncode == 0 and out.stdout else ""


async def patch_id(repo: str, commit: str) -> str:
    return await asyncio.to_thread(_patch_id, repo, commit)


def _same_patch_as_approved(repo: str, trunk: str, tip: str, approved: list[str]) -> bool:
    if (
        len(_git(repo, "rev-list", "--parents", "-n1", tip).split()) != 2
    ):  # one parent: a plain commit, not a merge
        return False
    want = _patch_id(repo, tip)
    if not want:
        return False
    for sha in approved:
        own = [sha, *_git(repo, "rev-list", "--no-merges", "-n", "50", sha, "--not", trunk).split()]
        if any(_patch_id(repo, c) == want for c in dict.fromkeys(own)):
            return True
    return False


async def _landed_copy(repo: str, tip: str, approved: list[str]) -> bool:
    """CARD-TRUTH C7: a card tip that is ALREADY on trunk and is a single commit with the same patch as a commit the reviewer approved
    (or one of the unmerged commits behind it) is the reviewed change under another sha: a cherry-pick onto another base, as when a
    fix-forward is carried by a second branch (WAKE-IDLE-FAST sat in review for 30 min after two deploys: the card's newest branch held
    the copy and the verdict named the original). Before it is on trunk this does not apply: the merge gate stays strict (a rebase needs
    a new verdict, as above). A copy that changes the patch, or a merge commit, is never covered."""
    from hub.teams import truth  # noqa: PLC0415

    trunk = await asyncio.to_thread(truth.trunk, repo)
    if not trunk or not await asyncio.to_thread(
        _ok, repo, "merge-base", "--is-ancestor", tip, trunk
    ):
        return False
    return await asyncio.to_thread(_same_patch_as_approved, repo, trunk, tip, approved)


@dataclass(frozen=True)
class Asked:
    """One of the card's reviewers (it has one, or two)."""

    reviewer: str
    verdict: str | None  # the one that holds for the card's tip now; None: still waited for
    earlier: bool  # they approved a commit of the card before


async def asked(db: Database, task_id: str) -> list[Asked]:
    """The card's reviewers with the verdict of each that holds now. "CHANGES" holds until answered by a new hand-in; "APPROVE" only while
    it covers the tip."""
    rows = await db.fetchall(
        "SELECT seat, sha, reviewer_id, verdict FROM both_card_reviews WHERE task_id=? ORDER BY seat",
        (task_id,),
    )
    out = []
    for r in rows:
        if r["sha"]:
            continue  # the row with no commit is the card's current state: who is asked, and what they say now
        # an answer of somebody who was asked in this place before is not theirs
        verdicts = {
            v["sha"]: v["verdict"] for v in rows if (v["seat"], v["reviewer_id"]) == (r["seat"], r["reviewer_id"])
        }  # fmt: skip
        holds = r["verdict"]
        if holds != "CHANGES":
            holds = "APPROVE" if await _covers(db, task_id, verdicts) else None
        earlier = any(sha and v == "APPROVE" for sha, v in verdicts.items())
        out.append(Asked(r["reviewer_id"], holds, earlier))
    return out


def together(verdicts: list[str | None]) -> str | None:
    """What a card's reviewers say between them: CHANGES of one is CHANGES, APPROVE takes all of them, else one is still waited for."""
    if "CHANGES" in verdicts:
        return "CHANGES"
    return "APPROVE" if verdicts and all(v == "APPROVE" for v in verdicts) else None


async def review(db: Database, task_id: str) -> tuple[bool, str | None]:
    """(was a verdict asked for or given, the verdict that holds for the card's tip now); None with asked=True: a verdict is still
    waited for."""
    given = [a.verdict for a in await asked(db, task_id)]
    return bool(given), together(given)


async def stands(db: Database, task_id: str) -> bool:
    """Does an APPROVE, of both reviewers where the card has two, cover the card's current tip?"""
    return (await review(db, task_id))[1] == "APPROVE"
