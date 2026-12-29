"""PIPELINE-TRUTH phase B: a branch belongs to a card, told by the git hook (hub_teams/assets/hub_card.py), never by an agent turn.

Who is asking comes from the token. For a commit the card is: one the message names, else the branch's card, else the member's ONE
card in progress. None of those: one line back, once per branch. The first commit takes a backlog card to In progress; a blocked card
is never moved. Repo, branch and ids are data: bounded, and only a card of the caller's own team is ever used."""

from __future__ import annotations

import os
import re
from typing import Any

from hub.auth.deps import AuthContext
from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import now
from hub.rooms.errors import HubError
from hub.rules import hygiene
from hub.teams import common as cm
from hub.teams import coverage, derive, late, pipeline, truth

BASES = ("main", "master", "HEAD")
BRANCH = re.compile(r"[A-Za-z0-9._/+-]{1,120}")
CARD_ID = re.compile(
    r"(?<![A-Za-z0-9])0[0-9A-HJKMNP-TV-Z]{25}(?![A-Za-z0-9])"
)  # a card id in a branch name is an explicit binding
SHA = re.compile(r"[0-9a-f]{40}")
OPEN_STATES = ("submitted", "working", "input_required", "review")
_CARD = (
    "SELECT t.message_id AS id, t.state, t.team_id, t.assignee_id, COALESCE(t.title, '') AS title,"
    " (SELECT b.created_at FROM task_blockers b WHERE b.task_id=t.message_id AND b.resolved_at IS NULL) AS blocked"
    " FROM tasks t JOIN team_members tm ON tm.team_id=t.team_id AND tm.agent_id=? AND tm.removed_at IS NULL"
    f" WHERE t.state IN ({','.join(repr(s) for s in OPEN_STATES)})"
)
_DONE = _CARD[: _CARD.index(" WHERE t.state")] + " WHERE t.state='completed'"


def _check(repo: str, branch: str, sha: str) -> str:
    if not repo.startswith("/") or len(repo) > 400:
        raise HubError(422, "repo must be an absolute path")
    if not BRANCH.fullmatch(branch):
        raise HubError(422, "bad branch name")
    if not SHA.fullmatch(sha):
        raise HubError(422, "sha must be a full commit id")
    return os.path.normpath(repo)


async def _card(db: Database, agent_id: str, task_id: str, reopen: bool = True) -> Any:
    """An open card of this member by id. `reopen`: a finished card of their own counts too (derive on), but only for an id somebody
    NAMED; an earlier binding never reopens a finished card (CARD-TRUTH)."""
    found = await db.fetchone(f"{_CARD} AND t.message_id=?", (agent_id, task_id))
    if (
        found is None and reopen and derive.ON
    ):  # PIPELINE-DERIVE: new work on a finished card of their own reopens it
        found = await db.fetchone(
            f"{_DONE} AND t.message_id=? AND t.assignee_id=?", (agent_id, task_id, agent_id)
        )
    return found


async def _over(db: Database, agent_id: str, task_id: str) -> str:
    """The id again when it is a finished card of a team of this member."""
    r = await db.fetchone(
        f"{_CARD[: _CARD.index(' WHERE t.state')]} WHERE t.message_id=? AND t.state NOT IN ({','.join(repr(s) for s in OPEN_STATES)})",
        (agent_id, task_id),
    )
    return task_id if r else ""


async def _too_late(db: Database, agent_id: str, task_id: str, branch: str, sha: str) -> None:
    """A commit reported for a finished card that it does not reopen: written on the card."""
    if task_id:
        said = f"commit {sha[:12]} on {branch} was reported after it was finished"
        await late.keep(db, agent_id, task_id, said)


async def _bound(db: Database, repo: str, branch: str) -> Any:
    return await db.fetchone(
        "SELECT task_id, tip FROM card_branches WHERE repo=? AND branch=?", (repo, branch)
    )


def _as_seen(row: Any) -> tuple[str | None, str | None]:
    return (row["task_id"], row["tip"]) if row else (None, None)


async def _keep(
    db: Database,
    agent_id: str,
    repo: str,
    branch: str,
    sha: str,
    task_id: str | None,
    patch: str,
    *,
    worked: bool = False,
    carry: bool = False,
    seen: tuple[str | None, str | None] | None = None,
) -> bool:
    """`seen` = (task, tip) of the branch as the caller read it ((None, None): no such branch), when what is kept depends on it:
    False, and nothing is written, when another commit was reported since. `worked`: the commit hook reports `sha`. Only such a tip is the card's work (PIPELINE-DERIVE). A branch moved to another
    card takes the first card's work with it only with `carry` (work not on trunk yet: a wrong binding being put right)."""
    ts = now()
    async with db.write() as c:
        if seen is not None and _as_seen(await _bound(db, repo, branch)) != seen:
            return False
        await c.execute(
            "INSERT INTO card_branches(repo, branch, task_id, agent_id, tip, updated_at, worked_tip) VALUES (?,?,?,?,?,?,?)"
            " ON CONFLICT(repo, branch) DO UPDATE SET task_id=excluded.task_id, agent_id=excluded.agent_id, tip=excluded.tip,"
            " updated_at=excluded.updated_at, worked_tip=CASE WHEN excluded.worked_tip != '' THEN excluded.worked_tip"
            " WHEN card_branches.task_id IS NOT NULL AND card_branches.task_id IS NOT excluded.task_id AND ? = 0 THEN ''"
            " ELSE card_branches.worked_tip END",
            (repo, branch, task_id, agent_id, sha, ts, sha if worked else "", int(carry)),
        )
        if worked:  # who made it: a lead who wrote a commit of a card does not review it by shipping it (hub.teams.reviews)
            await c.execute(
                "INSERT INTO commit_agents(sha, agent_id, at) VALUES (?,?,?) ON CONFLICT(sha) DO NOTHING",
                (sha, agent_id, ts),
            )
        if task_id:
            await c.execute(  # work committed after a verdict is not what was judged
                "UPDATE card_reviews SET verdict=NULL, verdict_by=NULL, verdict_at=NULL, requested_at='' WHERE task_id=? AND sha='' AND verdict='APPROVE'"
                " AND NOT EXISTS (SELECT 1 FROM card_commits WHERE sha=?)",
                (task_id, sha),
            )
            await c.execute(
                "INSERT INTO card_commits(sha, patch_id, task_id, at) VALUES (?,?,?,?) ON CONFLICT(sha) DO NOTHING",
                (sha, patch if SHA.fullmatch(patch) else "", task_id, ts),
            )
    return True


async def _stale(db: Database, repo: str, branch: str, sha: str, tip: str) -> bool:
    """Is a report of `sha` older than the recorded `tip`? Yes when the branch itself is at `tip` (so `sha` is an earlier commit,
    or one amended away), or, with the branch gone, when `sha` is on `tip`'s own line. git is asked only in a watched repository."""
    if repo not in await truth.repos(db):
        return False
    head = (
        await truth.git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}") or ""
    ).strip()
    if head:
        return head == tip
    return await truth.git(repo, "merge-base", "--is-ancestor", sha, tip) is not None


async def _on_trunk(repo: str, sha: str) -> bool:
    return await truth.git(repo, "merge-base", "--is-ancestor", sha, truth.trunk(repo)) is not None


async def _start(
    db: Database, state: Any, ctx: AuthContext, card: Any, branch: str, *, committed: bool = False
) -> None:
    """A card in the backlog whose work just began is In progress; a parked one only by a commit newer than its parking. Someone else's
    card is left where it is."""
    if card["state"] != "submitted":
        return
    if card["blocked"] and not (
        committed and await derive.worked_since(db, card["id"], card["blocked"])
    ):
        return
    if card["assignee_id"] not in (None, ctx.agent_id):
        return
    try:
        await pipeline.move_task(
            db, state, ctx, card["id"], "in_progress", f"first commit on {branch}"
        )
    except HubError:
        return  # paused, or moved meanwhile: the binding stands either way


async def commit(
    db: Database,
    state: Any,
    ctx: AuthContext,
    repo: str,
    branch: str,
    sha: str,
    *,
    cards: list[str] | None = None,
    none: bool = False,
    patch_id: str = "",
) -> dict[str, Any]:
    repo = _check(repo, branch, sha)
    quiet: dict[str, Any] = {"task_id": None, "line": ""}
    if branch in BASES or branch == truth.LIVE.get(repo):
        if not cm.is_owner(
            ctx
        ):  # PIPELINE-DERIVE step 8: who made this commit on main, for an "Unlinked:" card
            await coverage.committed_by(db, ctx.agent_id, sha)
        return quiet
    if none or cm.is_owner(ctx):
        return quiet
    me = ctx.agent_id
    if not await db.fetchone(
        "SELECT 1 FROM team_members WHERE agent_id=? AND removed_at IS NULL", (me,)
    ):
        return quiet
    card = None
    # CARD-TRUTH: a branch belongs to a card only by an id somebody WROTE: the commit message (subject or `card:` line), the branch's
    # name, or an earlier `hub-card bind/new`. Never "the member's one open card": that bound eng1-hub-wait to a card the work was not for.
    named = [*(cards or [])[:5], *CARD_ID.findall(branch)[:2]]
    over = (
        ""  # a finished card the commit is for, which it does not reopen: the report is kept there
    )
    for task_id in named:
        if card := await _card(db, me, task_id):
            break
        over = over or await _over(db, me, task_id)
    had = await _bound(db, repo, branch)
    seen = _as_seen(had)

    async def again() -> dict[str, Any]:
        """Another commit on this branch was reported between the look and the write (two hooks at the same moment): judged anew, or
        the older of the two could end up as the tip."""
        return await commit(db, state, ctx, repo, branch, sha, cards=cards, none=none, patch_id=patch_id)  # fmt: skip

    if had and had["tip"] != sha and await _stale(db, repo, branch, sha, had["tip"]):
        return quiet  # a spooled commit replayed after a newer one: the tip does not go back
    if card is None and had and had["task_id"]:
        card = await _card(db, me, had["task_id"], reopen=False)
    if card is None and had and had["task_id"]:
        # bound to a card that is finished (or another's): never rebound silently, never unbound; the person says which card
        await _too_late(db, me, over or await _over(db, me, had["task_id"]), branch, sha)
        return {
            "task_id": None,
            "line": f'branch {branch} is bound to a finished card ({had["task_id"]}): name the card in the commit message (`card: <id>`) or run `hub-card new "title"`',
        }
    if card is None:
        await _too_late(db, me, over, branch, sha)
        if not await _keep(db, me, repo, branch, sha, None, "", worked=True, seen=seen):
            return await again()
        if had and had["task_id"] is None:
            return quiet  # told already
        return {
            "task_id": None,
            "line": f'no card for branch {branch}: run `hub-card new "title"` (creates + binds) or `hub-card bind <id>`',
        }
    if not await _keep(db, me, repo, branch, sha, card["id"], patch_id, worked=True, seen=seen):
        return await again()
    if not had or had["task_id"] != card["id"]:
        async with db.write() as c:
            await audit(c, me, "task.bind", card["id"], {"branch": branch})
    await _start(db, state, ctx, card, branch, committed=True)
    if card["state"] == "completed":
        await derive.run(db, state, card["id"])
        await _too_late(db, me, card["id"], branch, sha)  # unless that reopened it
    return {"task_id": card["id"], "line": ""}


async def bind(
    db: Database,
    state: Any,
    ctx: AuthContext,
    repo: str,
    branch: str,
    sha: str,
    task_id: str,
) -> dict[str, Any]:
    repo = _check(repo, branch, sha)
    if branch in BASES:
        raise HubError(422, "make a branch first: work on main is not bound to one card")
    card = await _card(db, ctx.agent_id, task_id)
    if card is None:
        raise HubError(404, "no open card with that id in your team")
    if card["assignee_id"] not in (None, ctx.agent_id):
        raise HubError(403, "that card is assigned to someone else")
    carry = repo in await truth.repos(db) and not await _on_trunk(repo, sha)
    await _keep(db, ctx.agent_id, repo, branch, sha, card["id"], "", carry=carry)
    async with db.write() as c:
        await audit(c, ctx.agent_id, "task.bind", card["id"], {"branch": branch})
    await _start(db, state, ctx, card, branch)
    return {"task_id": card["id"], "line": f"branch {branch} is card {card['id']}"}


async def new(
    db: Database,
    state: Any,
    ctx: AuthContext,
    repo: str,
    branch: str,
    sha: str,
    title: str,
) -> dict[str, Any]:
    """Create a card and bind it; an open card of the same member for this branch, or with this title, is used instead."""
    repo = _check(repo, branch, sha)
    title = " ".join(title.split())
    had = await _bound(db, repo, branch)
    if had and had["task_id"]:
        card = await _card(db, ctx.agent_id, had["task_id"])
        if card and card["assignee_id"] == ctx.agent_id:
            return await bind(db, state, ctx, repo, branch, sha, card["id"])
    same = await db.fetchone(
        f"{_CARD} AND t.assignee_id=? AND t.title=?", (ctx.agent_id, ctx.agent_id, title)
    )
    if same:
        return await bind(db, state, ctx, repo, branch, sha, same["id"])
    teams = await db.fetchall(
        "SELECT t.id, t.home_dir FROM teams t JOIN team_members m ON m.team_id=t.id WHERE m.agent_id=? AND m.removed_at IS NULL"
        " AND t.status != 'archived' ORDER BY t.id",
        (ctx.agent_id,),
    )
    if not teams:
        raise HubError(403, "you are not in a team")
    team = next((t for t in teams if hygiene._is_repo(t["home_dir"], repo)), teams[0])  # noqa: SLF001
    made = await pipeline.add_task(db, state, ctx, team["id"], title, assignee=ctx.agent_id)
    return await bind(db, state, ctx, repo, branch, sha, made["id"])
