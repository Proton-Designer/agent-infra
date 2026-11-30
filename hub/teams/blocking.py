"""PIPELINE-TRUTH phase F: the three places where work without a card can be stopped, each through an evidence-gate mode
(observe until the owner says otherwise): a commit no card can be found for, a merge to main whose card has no APPROVE, a deploy
of commits no card names. The way through is always `card: none (<reason>)` in the message; the digest counts those.
Needs HUB_PIPELINE_TRUTH and HUB_EVIDENCE_GATES; with either off nothing is checked."""

from __future__ import annotations

from typing import Any

from hub.db.conn import Database
from hub.gates import service as gates
from hub.teams import binding, truth

MAX_MERGED = 50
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


async def merge(
    db: Database, notifier: Any, agent_id: str, cards: list[str], none: bool, merged: list[str]
) -> dict[str, Any]:
    """A merge to main: every card it carries is in review (or done) with APPROVE."""
    passed = {"block": False, "line": ""}
    if not _on() or none:
        return passed
    shas = merged[:MAX_MERGED]
    marks = ",".join("?" * len(shas)) or "''"
    found = await db.fetchall(
        f"SELECT task_id FROM card_commits WHERE sha IN ({marks})"  # noqa: S608 (marks only)
        f" UNION SELECT task_id FROM card_branches WHERE tip IN ({marks}) AND task_id IS NOT NULL",
        (*shas, *shas),
    )
    ids = list(dict.fromkeys([*cards[:10], *(r["task_id"] for r in found)]))
    why = []
    known = 0
    for task_id in ids:
        r = await db.fetchone(
            "SELECT t.state, v.verdict FROM tasks t LEFT JOIN card_reviews v ON v.task_id=t.message_id AND v.sha=''"
            " WHERE t.message_id=? AND t.team_id IS NOT NULL",
            (task_id,),
        )
        if r is None:
            continue
        known += 1
        if r["state"] not in ("review", "completed") or r["verdict"] != "APPROVE":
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
