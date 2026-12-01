"""PIPELINE-TRUTH phase F: the three places where work without a card can be stopped, each through an evidence-gate mode
(observe until the owner says otherwise): a commit no card can be found for, a merge to main whose card has no APPROVE, a deploy
of commits no card names. The way through is always `card: none (<reason>)` in the message; the digest counts those.
Needs HUB_PIPELINE_TRUTH and HUB_EVIDENCE_GATES; with either off nothing is checked. One exception (PIPELINE-DERIVE): with
HUB_PIPELINE_DERIVE on, a merge into main tied to no card is refused outright."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from hub.db.audit import audit
from hub.db.conn import Database
from hub.gates import service as gates
from hub.teams import approval, binding, derive, truth

MAX_MERGED = 50
MAX_BRANCHES = 10
WAY_OUT = "or add `card: none (<reason>)` to the message"


def _on() -> bool:
    return truth.ON and gates.ON


def _said(verdict: gates.Verdict, help_: str) -> dict[str, Any]:
    """One line only when the agent must act (or was let through): observe records and stays silent."""
    if verdict.blocked:
        return {"block": True, "line": f"{verdict.message}. {help_}"}
    return {"block": False, "line": verdict.message if verdict.mode == "enforce" else ""}


async def commit(
    db: Database, notifier: Any, agent_id: str, repo: str, branch: str, cards: list[str], none: bool
) -> dict[str, Any]:
    """A commit on a branch: some card must be findable the way the post-commit binding finds it."""
    passed = {"block": False, "line": ""}
    if not _on() or none or branch in binding.BASES:
        return passed
    if not await db.fetchone(
        "SELECT 1 FROM team_members WHERE agent_id=? AND removed_at IS NULL", (agent_id,)
    ):
        return passed
    for task_id in cards[:5]:
        if await binding._card(db, agent_id, task_id):  # noqa: SLF001
            return passed
    had = await binding._bound(db, repo, branch)  # noqa: SLF001
    if had and had["task_id"] and await binding._card(db, agent_id, had["task_id"]):  # noqa: SLF001
        return passed
    mine = await db.fetchall(
        f"{binding._CARD} AND t.assignee_id=? AND t.state='working'",
        (agent_id, agent_id),  # noqa: SLF001
    )
    if len(mine) == 1:
        return passed
    verdict = await gates.check(
        db,
        notifier,
        "card_commit",
        agent_id,
        f"commit on {branch} resolves to no card",
        session=f"{repo}:{branch}",
    )
    return _said(verdict, f'Run `hub-card new "title"` or `hub-card bind <id>`, {WAY_OUT}')


async def _carried(
    db: Database, repo: str, cards: list[str], shas: list[str], branches: list[str]
) -> list[str]:
    """The team cards a merge carries: named in its message, bound to a commit it brings, or to a branch it merges."""
    marks = ",".join("?" * len(shas)) or "''"
    named = ",".join("?" * len(branches)) or "''"
    found = await db.fetchall(
        f"SELECT task_id FROM card_commits WHERE sha IN ({marks})"  # noqa: S608 (marks only)
        f" UNION SELECT task_id FROM card_branches WHERE tip IN ({marks}) AND task_id IS NOT NULL"
        f" UNION SELECT task_id FROM card_branches WHERE repo=? AND branch IN ({named}) AND task_id IS NOT NULL",
        (*shas, *shas, repo, *branches),
    )
    ids = dict.fromkeys([*cards[:10], *(r["task_id"] for r in found)])
    return [
        i
        for i in ids
        if await db.fetchone("SELECT 1 FROM tasks WHERE message_id=? AND team_id IS NOT NULL", (i,))
    ]


async def unlinked_merge(
    db: Database,
    agent_id: str,
    repo: str,
    cards: list[str],
    none: bool,
    merged: list[str],
    branches: list[str],
) -> dict[str, Any] | None:
    """PIPELINE-DERIVE: with derive on, a merge into main of a repository the hub watches must come from a bound branch or name a
    card. Not a gate with modes: a card nobody can tie to the merge would never move. `card: none (<reason>)` passes."""
    if not derive.ON or none or repo not in await truth.repos(db):
        return None
    if not await db.fetchone(
        "SELECT 1 FROM team_members WHERE agent_id=? AND removed_at IS NULL", (agent_id,)
    ):
        return None
    if await _carried(db, repo, cards, merged[:MAX_MERGED], branches[:MAX_BRANCHES]):
        return None
    async with db.write() as c:
        await audit(
            c,
            agent_id,
            "pipeline.merge_refused",
            Path(repo).name,
            {"head": (merged or [""])[0][:12]},
        )
    return {
        "block": True,
        "line": "Blocked: this merge into main names no card and its branch is bound to none. `git merge --abort`, then "
        f"add `card: <id>` to the message (or its owner runs `hub-card bind <id>` on the branch), {WAY_OUT}",
    }


async def merge(
    db: Database,
    notifier: Any,
    agent_id: str,
    cards: list[str],
    none: bool,
    merged: list[str],
    repo: str = "",
    branches: list[str] | None = None,
) -> dict[str, Any]:
    """A merge to main: with derive on it must be tied to a card; then (a gate with modes) every card it carries is in review
    (or done) with APPROVE."""
    passed = {"block": False, "line": ""}
    if refused := await unlinked_merge(db, agent_id, repo, cards, none, merged, branches or []):
        return refused
    if not _on() or none:
        return passed
    shas = merged[:MAX_MERGED]
    ids = await _carried(db, repo, cards, shas, (branches or [])[:MAX_BRANCHES])
    why = []
    known = 0
    for task_id in ids:
        r = await db.fetchone(
            "SELECT t.state FROM tasks t WHERE t.message_id=? AND t.team_id IS NOT NULL",
            (task_id,),
        )
        if r is None:
            continue
        known += 1
        if r["state"] not in ("review", "completed") or not await approval.stands(db, task_id):
            why.append(f"card {task_id} has no APPROVE in review")
    if not known:
        why = ["the merge names no card"]
    if not why:
        return passed
    verdict = await gates.check(
        db, notifier, "card_merge", agent_id, why[0], session=(shas[0] if shas else ""),
    )  # fmt: skip
    return _said(
        verdict,
        f"`git merge --abort`, ask for the review on the card (move_task reviewer), {WAY_OUT}",
    )


async def deploy(db: Database, notifier: Any, actor: str, repo: str, span: str) -> dict[str, Any]:
    """A deploy of `span` (old..new): no commit in it may be unlinked."""
    if not _on():
        return {"block": False, "line": ""}
    shas, _ = await truth.named(db)
    rows = await db.fetchall("SELECT patch_id FROM card_commits WHERE patch_id != ''")
    out = await truth.unlinked(repo, shas, {r["patch_id"] for r in rows}, span=span)
    if not out:
        return {"block": False, "line": ""}
    listed = ", ".join(f"{u['sha']} {u['subject'][:60]}" for u in out[:10])
    verdict = await gates.check(
        db,
        notifier,
        "card_deploy",
        actor,
        f"{len(out)} unlinked commit(s) in the range",
        session=span,
    )
    line = f"{verdict.message or f'{len(out)} unlinked commit(s)'}: {listed}"
    return {"block": verdict.blocked, "line": line}
