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


async def _newest(db: Database, task_id: str) -> tuple[str, str, bool]:
    """(repo, tip, checked) of the card's newest bound branch; ("", "", True) when it has none. Not checked: the hub does not
    know that repository, so no git ran there and the tip is only the last one it was told."""
    from hub.teams import truth  # truth reads verdicts through hygiene, which reads this

    r = await db.fetchone(
        "SELECT repo, branch, tip FROM card_branches WHERE task_id=? ORDER BY updated_at DESC, rowid DESC LIMIT 1",
        (task_id,),
    )
    if r is None:
        return "", "", True
    repo = await asyncio.to_thread(os.path.realpath, r["repo"])
    if repo not in await truth.repos(db):
        log.warning(
            "approval: repository not known to the hub", extra={"task": task_id, "repo": repo}
        )
        return repo, r["tip"], False
    live = await asyncio.to_thread(
        _git, repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{r['branch']}"
    )
    return repo, live or r["tip"], True


async def current_tip(db: Database, task_id: str) -> str:
    return (await _newest(db, task_id))[1]


async def stands(db: Database, task_id: str) -> bool:
    """True when the card's verdict now is APPROVE and it covers the card's current tip (a card with no branch: APPROVE is enough)."""
    rows = await db.fetchall("SELECT sha, verdict FROM card_reviews WHERE task_id=?", (task_id,))
    verdicts = {r["sha"]: r["verdict"] for r in rows}
    if verdicts.get("") != "APPROVE":
        return False
    repo, tip, checked = await _newest(db, task_id)
    if not tip:
        return True
    if not checked:
        return False
    approved = [sha for sha, verdict in verdicts.items() if sha and verdict == "APPROVE"]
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
    return False


async def review(db: Database, task_id: str) -> tuple[bool, str | None]:
    """(was a verdict asked for or given, the verdict that holds for the card's tip now). "CHANGES" holds until answered by a new
    hand-in; "APPROVE" only while it covers the tip; None with asked=True: a verdict is still waited for."""
    r = await db.fetchone("SELECT verdict FROM card_reviews WHERE task_id=? AND sha=''", (task_id,))
    if r is None:
        return False, None
    if r["verdict"] == "APPROVE" and not await stands(db, task_id):
        return True, None
    return True, r["verdict"]
