"""PIPELINE-DERIVE: a card's stage is computed from git, never written by an agent (HUB_PIPELINE_DERIVE=1, needs PIPELINE_TRUTH).

The tip rule, over the card's NEWEST bound branch (card_branches):
  working    the branch carries work of this card
  review     its tip reached main (noted "merged")
  completed  its tip is in what is live: the repository's live branch, else the deployed checkout. A repository with neither is
             never completed by this rule.
A commit counts as landed when it is an ancestor of that head, or every commit the head lacks has its patch there (git cherry:
cherry-pick, rebase). A tip counts only if a commit hook or a rebase put it there (card_branches.worked_tip): a branch bound
before its first commit points at somebody else's work, which is already live.
A card whose verdict is asked for and not yet given is in review. Moves forward, with two exceptions: a completed card that gets
new commits after it completed, not yet on main, is reopened (one card is one shippable piece; more steps are more cards); and a
card completed on a deploy that was rolled back goes back to review. A parked card (hub.teams.blockers) stays parked until somebody takes it
up or a commit is made on it that is newer than the parking. A blocked card, a card whose reviewer asked for changes, and
an assignee with `pipeline_hygiene` off are left alone; a card with a reviewer is completed only after APPROVE. A card with no
branch is not derived at all. A card it covers is written by nothing else here: the commit-mention mover leaves it alone."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import now
from hub.delivery import reminders
from hub.delivery import tasks as dtasks
from hub.rules import hygiene
from hub.teams import approval, truth
from hub.teams import common as cm

ON = False
STATE_KEY = "pipeline_derive"
OPEN = ("submitted", "working", "input_required", "review")
RANK = {"submitted": 0, "working": 1, "review": 2, "completed": 3}
STAGE = {
    "submitted": "backlog",
    "working": "in_progress",
    "review": "review",
    "completed": "complete",
}


@dataclass(frozen=True)
class Head:
    main: str  # the commit of main (or the live branch)
    live: str  # the commit that is live; "" when the repository has no live branch and no deploy


@dataclass(frozen=True)
class Card:
    id: str
    team_id: str
    assignee_id: str | None
    state: str
    title: str
    blocked: bool
    parked: str = ""  # since when: a backlog card that was put aside
    report: bool = False  # the card says it is a report (`kind: report` in its details, or a [report] title): no code to deploy


@dataclass(frozen=True)
class Move:
    card: Card
    to: str | None  # the derived state, None = nothing to derive
    why: str
    held: str = ""  # why a derived state is not applied
    live: str = ""  # the live commit a completion rests on (so that a rollback can take it back)


def _settling(after_deploy: bool) -> bool:
    """A deploy is being checked, so what is live is not known. prod.sh switches the deploy dir before its health checks: while
    it holds its lock, only its own call (made after they passed) may believe that head."""
    from ops import hold

    deploy = truth.DEPLOY_DIR
    return deploy is not None and not after_deploy and hold.deploying(str(deploy.parent))


async def heads(repo: str, after_deploy: bool = False) -> Head | None:
    main = (
        await truth.git(repo, "rev-parse", "--verify", "--quiet", truth.trunk(repo)) or ""
    ).strip()
    if not main:
        return None
    if truth.live_branch(repo):
        return Head(main, main)
    live = ""
    deploy = truth.DEPLOY_DIR
    if deploy is not None and not _settling(after_deploy) and (deploy / ".git").exists():
        at = (await truth.git(str(deploy), "rev-parse", "HEAD") or "").strip()
        # the deployed checkout counts for this repository only if its head is a commit of it
        if at and await truth.git(repo, "cat-file", "-e", f"{at}^{{commit}}") is not None:
            live = at
    return Head(main, live)


async def landed(repo: str, tip: str, head: str) -> bool:
    if not head or await truth.git(repo, "cat-file", "-e", f"{tip}^{{commit}}") is None:
        return False
    if await truth.git(repo, "merge-base", "--is-ancestor", tip, head) is not None:
        return True
    lacking = (await truth.git(repo, "cherry", head, tip) or "").split("\n")
    marks = [line[:1] for line in lacking if line]
    return bool(marks) and all(m == "-" for m in marks)


async def parents(db: Database) -> set[str]:
    """Cards that have child cards (canceled or failed children do not count)."""
    rows = await db.fetchall(
        "SELECT DISTINCT parent_id FROM tasks WHERE parent_id IS NOT NULL AND state NOT IN ('canceled','failed')"
    )
    return {r["parent_id"] for r in rows}


async def parent_refusal(db: Database, task_id: str, to: str) -> str:
    """Why a hand move of this card to `to` is refused ("" = it is not): a parent's stage follows its children. Ending it
    (canceled, failed) and blocking it stay possible."""
    if ON and to not in ("canceled", "failed", "input_required") and task_id in await parents(db):
        return "this card has child cards: its stage follows theirs (move or finish those)"
    return ""


async def rollup(
    db: Database, state: Any = None, task_id: str | None = None, after_deploy: bool = False
) -> list[str]:
    """Each parent goes where its children are: any started = in progress, all complete = complete (and back to in progress when
    a child is added or reopened); none started and some parked = parked. `task_id`: only the parent of that card, or that card. The ids moved."""
    if not ON:
        return []
    rows = await db.fetchall(
        "SELECT t.parent_id AS parent, t.state, (SELECT b.until_id FROM task_blockers b WHERE b.task_id=t.message_id"
        " AND b.resolved_at IS NULL AND t.state='submitted') AS until FROM tasks t WHERE t.parent_id IS NOT NULL AND t.state NOT IN"
        " ('canceled','failed') AND (:t IS NULL OR t.parent_id=:t OR t.parent_id=(SELECT parent_id FROM tasks WHERE message_id=:t))",
        {"t": task_id},
    )
    children: dict[str, list[str]] = {}
    rests: dict[str, list[str]] = {}  # parent -> until when each parked child is parked
    for r in rows:
        children.setdefault(r["parent"], []).append(r["state"])
        rests.setdefault(r["parent"], []).extend([r["until"]] if r["until"] else [])
    moved = []
    for parent, states in children.items():
        done = sum(s == "completed" for s in states)
        if done == len(states):
            to, why = "completed", f"all {done} child cards complete"
        elif rests[parent] and all(s in ("completed", "submitted") for s in states):
            # no child is being worked on and some were put aside: so is the parent, until the first of them is due
            to, why = "submitted", "its unfinished child cards are parked"
        elif any(s != "submitted" for s in states):
            to, why = "working", f"{done} of {len(states)} child cards complete"
        else:
            continue
        cards = await _cards(db, (*OPEN, "completed"), parent)
        if to == "completed":
            held = await _own_unfinished(db, parent, after_deploy)
            if held is None:
                continue  # not known during a deploy: the parent is left as it is
            if held[1]:
                to, why = held[0], f"{why}, but {held[1]}"
        for card in cards:
            if to == "submitted":
                if not (card.parked or card.blocked) and await _park(
                    db, state, card, why, min(rests[parent])
                ):
                    moved.append(card.id)
            elif (
                card.state != to
                and not card.blocked
                and await _apply(db, state, Move(card, to, why))
            ):
                moved.append(card.id)
    return moved


async def _park(db: Database, state: Any, card: Card, why: str, until: str) -> bool:
    from hub.teams import blockers  # lazy: it moves cards through the pipeline

    r = await db.fetchone(
        "SELECT t.message_id, t.team_id, t.assignee_id, t.state, m.lead_agent_id AS lead FROM tasks t JOIN teams m ON m.id=t.team_id"
        " WHERE t.message_id=? AND t.state=?",
        (card.id, card.state),
    )
    if r is None:
        return False
    async with db.write() as c:
        posted = await blockers.park_in(c, r, r["lead"], "system", why, until, by="git")
    if posted is None:
        return False
    await blockers._moved(db, state, r, "backlog", STAGE[card.state], posted, "system")  # noqa: SLF001
    return True


async def _own_unfinished(db: Database, card_id: str, after_deploy: bool) -> tuple[str, str] | None:
    """(the state a parent stays in although its children are done, why): its own reviewer asked for changes or has not
    answered, or work on a branch of its own is not in what is live. ("", "") = nothing; None = cannot be told now."""
    done = ("", "")
    review = await _review(db, card_id)
    state = await db.fetchone("SELECT state FROM tasks WHERE message_id=?", (card_id,))
    if (
        state is None or state["state"] != "completed"
    ):  # a verdict, given or left over, never reopens a finished card
        if review.verdict == "CHANGES":
            return "working", "changes were asked on this card"
        if review.asked and review.verdict is None:
            # in review: a verdict is recorded only there
            return "review", "this card waits for its reviewer"
    r = await db.fetchone(
        "SELECT repo, branch, tip, worked_tip FROM card_branches WHERE task_id=? ORDER BY updated_at DESC, rowid DESC LIMIT 1",
        (card_id,),
    )
    if r is None or r["worked_tip"] != r["tip"] or r["repo"] not in await truth.repos(db):
        return done
    head = await heads(r["repo"], after_deploy)
    if head is None:
        return done
    if not head.live and _settling(after_deploy):
        return None  # main is not what is live: no guess from it
    if await landed(r["repo"], r["tip"], head.live or head.main):
        return done
    return "working", f"its own branch {r['branch']} is not in yet"


async def covered(db: Database) -> set[str]:
    """The cards derive alone moves: those with a branch, in a repository the hub watches, that a commit hook has reported, and
    parents of other cards."""
    if not ON:
        return set()
    watched = set(await truth.repos(db))
    rows = await db.fetchall(
        "SELECT task_id, repo FROM card_branches WHERE task_id IS NOT NULL AND worked_tip != ''"
    )
    return {r["task_id"] for r in rows if r["repo"] in watched} | await parents(db)


REPORT_LINE = re.compile(r"^[ \t]*[-*]?[ \t]*kind[ \t]*:[ \t]*report\b", re.M | re.I)


def _is_report(title: str, body: str | None) -> bool:
    """Positive evidence that a card is a report (an audit, a review, a verification: no code to deploy): the dispatcher wrote
    `kind: report` in its details or opened its title with [report]. A card with no branch row is NOT thereby a report: the code may
    simply never have been bound."""
    return title.lstrip().lower().startswith("[report]") or bool(REPORT_LINE.search(body or ""))


async def _cards(db: Database, states: tuple[str, ...], task_id: str | None = None) -> list[Card]:
    rows = await db.fetchall(
        "SELECT t.message_id AS id, t.team_id, t.assignee_id, t.state, COALESCE(t.title, '') AS title,"
        " (SELECT m.body FROM messages m WHERE m.id=t.message_id) AS body,"
        " (SELECT b.created_at FROM task_blockers b WHERE b.task_id=t.message_id AND b.resolved_at IS NULL) AS waits FROM tasks t"
        f" WHERE t.team_id IS NOT NULL AND t.state IN ({','.join('?' * len(states))}) AND (? IS NULL OR t.message_id=?)"  # noqa: S608
        " ORDER BY t.message_id",
        (*states, task_id, task_id),
    )
    return [
        Card(r["id"], r["team_id"], r["assignee_id"], r["state"], r["title"],
             (bool(r["waits"]) and r["state"] != "submitted") or r["state"] == "input_required",
             str(r["waits"] or "") if r["state"] == "submitted" else "", _is_report(r["title"], r["body"]))
        for r in rows
    ]  # fmt: skip


@dataclass(frozen=True)
class Review:
    asked: bool = False  # a verdict was requested or given on this card
    verdict: str | None = None  # the one that holds now; None while asked: still waited for


async def _review(db: Database, card_id: str) -> Review:
    """hub/teams/approval.py decides: an APPROVE counts only while it covers the card's current tip, never after a rebase."""
    return Review(*await approval.review(db, card_id))


async def derive(db: Database, card: Card, watched: dict[str, Head]) -> Move:
    """What git says about this card. Reads only."""
    rows = await db.fetchall(
        "SELECT repo, branch, tip, worked_tip FROM card_branches WHERE task_id=? ORDER BY updated_at DESC, rowid DESC",
        (card.id,),
    )
    if not rows:
        # CARD-TRUTH C1: only a card that says it is a report completes on its reviewer's APPROVE (a reviewer's APPROVE often names a
        # sha, the commit of the review file, so a sha proves nothing either way). Absence of a branch row proves nothing: feature code
        # whose branch was never bound must still be shipped. A card WITH a branch still needs its deploy.
        review = await _review(db, card.id)
        if card.state == "review" and card.report and review.verdict == "APPROVE":
            held = "blocked" if card.blocked else ""
            return Move(
                card, "completed", "approved by its reviewer; a report, no branch to deploy", held
            )
        return Move(card, None, "no branch")
    if (
        rows[0]["repo"] not in watched
    ):  # git runs only there; an older branch never decides for a newer one
        return Move(card, None, "its newest branch is in a repository the hub does not watch")
    newest = rows[0]
    repo, branch, tip = newest["repo"], newest["branch"], newest["tip"]
    where = f"{Path(repo).name}:{branch} @{tip[:8]}"
    review = await _review(db, card.id)
    fresh = card.parked != "" and await worked_since(db, card.id, card.parked)

    def says(to: str, why: str, held: str = "") -> Move:
        if card.blocked:
            held = "blocked"
        elif card.parked and not fresh:
            held = "parked"
        elif review.verdict == "CHANGES":
            held = "changes asked"
        return Move(card, to, why, held, head.live if to == "completed" else "")

    head = watched[repo]

    if newest["worked_tip"] != tip:
        if any(r["worked_tip"] for r in rows):
            return says("working", f"{where}: no commit of this card at that tip")
        return Move(card, None, f"{where}: bound, no commit yet")
    if await landed(repo, tip, head.live):
        if review.asked and review.verdict != "APPROVE":
            return says("review", f"deployed {head.live[:8]}, waiting for its reviewer ({where})")
        return says("completed", f"deployed {head.live[:8]} ({where})")
    if await landed(repo, tip, head.main):
        return says("review", f"merged {head.main[:8]} ({where})")
    if review.asked and review.verdict is None:
        return says("review", f"verdict asked ({where})")
    return says("working", f"work on {where}")


async def worked_since(db: Database, card_id: str, since: str) -> bool:
    """Was a commit made on this card after `since`? Not one that is only heard of later (a machine that was offline), where git can say
    so, and not the same change under a new id (a rebase)."""
    rows = await db.fetchall(
        "SELECT c.sha FROM card_commits c WHERE c.task_id=? AND c.at > ? AND (c.patch_id='' OR NOT EXISTS (SELECT 1 FROM card_commits o"
        " WHERE o.task_id=c.task_id AND o.patch_id=c.patch_id AND o.at <= ?)) ORDER BY c.at DESC LIMIT 20",
        (card_id, since, since),
    )
    repos = await truth.repos(db) if rows else []
    for r in rows:
        made = [(await truth.git(repo, "log", "-1", "--format=%ct", r["sha"]) or "").strip() for repo in repos]  # fmt: skip
        known = [float(m) for m in made if m]
        if not known or max(known) >= int(_seconds(since)):
            return True
    return False


async def _reopened(db: Database, card: Card, watched: dict[str, Head]) -> Move | None:
    """A completed card with a commit made after its completion that main does not have. Not one that is only reported, or bound, later."""
    done = await db.fetchone("SELECT updated_at AS at FROM tasks WHERE message_id=?", (card.id,))
    assert (
        done is not None
    )  # the card exists: it was just read. Nothing touches a finished card's updated_at
    rows = await db.fetchall(
        "SELECT repo, branch, tip, worked_tip, updated_at FROM card_branches WHERE task_id=?"
        " ORDER BY updated_at DESC, rowid DESC",
        (card.id,),
    )
    newest = next((r for r in rows if r["repo"] in watched), None)
    if (
        newest is None
        or newest["worked_tip"] != newest["tip"]
        or newest["updated_at"] <= done["at"]
        or not await worked_since(db, card.id, done["at"])
    ):
        return None
    head = watched[newest["repo"]]
    if await landed(newest["repo"], newest["tip"], head.main) or await landed(
        newest["repo"], newest["tip"], head.live
    ):
        return None
    return Move(card, "working", f"reopened, new work on {newest['branch']}")


async def _apply(db: Database, state: Any, move: Move) -> bool:
    card, to = move.card, str(move.to)
    note = f"auto: {move.why}"[:300]
    async with db.write() as c:
        cur = await c.execute(
            "UPDATE tasks SET state=?, updated_at=?, blocked_since=NULL, claimed_at=COALESCE(claimed_at, ?)"
            " WHERE message_id=? AND state=? AND NOT EXISTS (SELECT 1 FROM task_blockers b WHERE b.task_id=message_id"
            " AND b.resolved_at IS NULL AND b.created_at != ?)",  # its parking, as it was read, ends with this move
            (to, now(), now(), card.id, card.state, card.parked),
        )
        if cur.rowcount != 1:
            return False  # moved or blocked since it was read: that stands
        detail = {"from": card.state, "to": to, "note": note, "by": "git"}
        await audit(
            c,
            "system",
            "task.stage",
            card.id,
            {**detail, "live": move.live} if move.live else detail,
        )
        posted = await dtasks._record_update(c, card.id, "system", to, note, None)  # noqa: SLF001
    if state is not None:
        await dtasks._announce(db, state.notifier, "system", posted)  # noqa: SLF001
        await cm.emit(
            state, db, "task.stage",
            {"task_id": card.id, "team_id": card.team_id, "stage": STAGE[to], "from_stage": STAGE[card.state],
             "assignee_id": card.assignee_id},
            card.team_id,
        )  # fmt: skip
    return True


async def _watched(db: Database, after_deploy: bool = False) -> dict[str, Head]:
    return {
        repo: head for repo in await truth.repos(db) if (head := await heads(repo, after_deploy))
    }


async def _rolled_back(db: Database, watched: dict[str, Head], task_id: str | None) -> list[Move]:
    """Cards completed (here, in the last DAYS) on a live commit that is no longer in what is live, and whose work is not either."""
    since = (
        (datetime.now(UTC) - timedelta(days=truth.DAYS))
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )
    out = []
    # the moves of those days once, not the log once per card: 650 finished cards took 10 s of every ten minutes
    lasts = {
        r["card"]: r
        for r in await db.fetchall(
            "SELECT target AS card, json_extract(detail,'$.to') AS t, json_extract(detail,'$.live') AS live FROM audit_log"
            " WHERE action='task.stage' AND at >= ? ORDER BY rowid",
            (since,),
        )
    }
    for card in await _cards(db, ("completed",), task_id):
        last = lasts.get(card.id)
        if last is None or last["t"] != "completed" or not last["live"]:
            continue  # closed by hand, or long ago
        row = await db.fetchone(
            "SELECT repo, tip FROM card_branches WHERE task_id=? ORDER BY updated_at DESC, rowid DESC LIMIT 1",
            (card.id,),
        )
        head = watched.get(row["repo"]) if row else None
        if row is None or head is None or not head.live:
            continue
        if await landed(row["repo"], last["live"], head.live) or await landed(
            row["repo"], row["tip"], head.live
        ):
            continue
        out.append(Move(card, "review", f"rolled back, {head.live[:8]} is live"))
    return out


async def run(
    db: Database, state: Any = None, task_id: str | None = None, after_deploy: bool = False
) -> list[str]:
    """Move every card to what git says. The ids moved. `after_deploy`: prod.sh calls, its health checks done."""
    if not ON:
        return []
    watched = await _watched(db, after_deploy)
    moved = []
    for move in await _rolled_back(db, watched, task_id):
        if not move.card.blocked and await _apply(db, state, move):
            moved.append(move.card.id)
    above = await parents(db)  # their children decide, not a branch of their own
    for card in await _cards(db, OPEN, task_id):
        if card.id in above:
            continue
        move = await derive(db, card, watched)
        if move.to is None or move.held or RANK[move.to] <= RANK.get(card.state, 99):
            continue
        if card.assignee_id and not await hygiene._follows_rule(db, card.assignee_id):  # noqa: SLF001
            continue
        if await _apply(db, state, move):
            moved.append(card.id)
    # only completed cards that a branch was written to since: the rest cannot have new work
    again = await db.fetchall(
        "SELECT DISTINCT t.message_id AS id FROM tasks t JOIN card_branches b ON b.task_id=t.message_id"
        " WHERE t.state='completed' AND b.updated_at > t.updated_at AND (? IS NULL OR t.message_id=?)",
        (task_id, task_id),
    )
    for row in again:
        for card in await _cards(db, ("completed",), row["id"]) if row["id"] not in above else []:
            move = await _reopened(db, card, watched)
            if move and not card.blocked and await _apply(db, state, move):
                moved.append(card.id)
    moved += await rollup(db, state, task_id, after_deploy)
    if task_id is None:  # a whole pass: what the board's badges say
        await _record(db, watched, after_deploy)
        await chase_reviewers(
            db, state, watched
        )  # every pass: a deploy by any path, once per (card, live commit)
    return moved


async def chase_reviewers(db: Database, state: Any, watched: dict[str, Head]) -> list[str]:
    """CARD-TRUTH A: a card whose work is LIVE but which waits for its reviewer's verdict stays in review on purpose, but nobody was
    told, and the verdict (sent as a message, or refused) was never recorded: DISK-LEAK and SUPERVISOR-MEM sat there for a day. After a
    deploy the reviewer (with two: each who has not answered) gets one system DM per (card, live commit): ids and the command only. Returns the cards chased."""
    from hub.messages import system_posts  # noqa: PLC0415 (a late import: messages sit above derive)

    chased = []
    for card in await _cards(db, ("review",), None):
        move = await derive(db, card, watched)
        if card.blocked or move.to != "review" or "waiting for its reviewer" not in move.why:
            continue
        live = move.why.split("deployed ", 1)[1][:8] if "deployed " in move.why else ""
        for row in await db.fetchall(  # each reviewer whose own answer is missing
            "SELECT r.seat, r.reviewer_id, (SELECT substr(b.tip, 1, 12) FROM card_branches b WHERE b.task_id=r.task_id ORDER BY"
            " b.updated_at DESC, b.rowid DESC LIMIT 1) AS tip FROM both_card_reviews r WHERE r.task_id=? AND r.sha='' AND r.verdict IS NULL"
            " ORDER BY r.seat",
            (card.id,),
        ):
            key = f"chase:{card.id}:{live}" + (":second" if row["seat"] == 2 else "")
            if await db.fetchone("SELECT 1 FROM hub_state WHERE key=?", (key,)):
                continue
            text = (
                f"Card {card.id} is live ({live}) and waits for your verdict on its commit {row['tip']}: "
                f"`hub-card verdict {card.id} APPROVE|CHANGES <review-file>` (a verdict sent as a message is not recorded)."
            )
            data = {"kind": "verdict_chase", "card": card.id, "tip": row["tip"]}
            async with db.write() as c:
                if not await reminders.stands(c, row["reviewer_id"], data):
                    continue  # finished, blocked, answered or given to another reviewer since it was read
                asked = await c.execute(
                    "INSERT OR IGNORE INTO hub_state(key, value, updated_at) VALUES (?,?,?)",
                    (key, "1", now()),
                )
                if asked.rowcount != 1:
                    continue  # by another pass (the hub's own and the one after a deploy are two programs)
                room, seq = await system_posts.insert_agent(c, row["reviewer_id"], text, data)
            notifier = getattr(state, "notifier", None)
            if notifier is not None and seq is not None:
                await system_posts.published(notifier, room, seq, row["reviewer_id"])
            chased = list(dict.fromkeys([*chased, card.id]))
    return chased


async def _record(db: Database, watched: dict[str, Head], after_deploy: bool) -> None:
    """Which cards were held against git just now, and where git disagrees with the board (a hand move, a rollback, work not
    merged under a finished card). Held cards (blocked, changes asked) disagree on purpose and are not listed. Nothing is written
    while a deploy is still being checked: what is live is not known then."""
    if _settling(after_deploy):
        return
    at = (
        datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    )  # before the cards are read
    since = (
        (datetime.now(UTC) - timedelta(days=truth.DAYS))
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )
    above = await parents(db)
    recent = {
        r["message_id"]
        for r in await db.fetchall("SELECT message_id FROM tasks WHERE updated_at >= ?", (since,))
    }
    checked, mismatch = [], {}
    for card in await _cards(db, (*OPEN, "completed")):
        if card.id in above or (card.state == "completed" and card.id not in recent):
            continue
        move = await derive(db, card, watched)
        if move.to is None:
            continue
        checked.append(card.id)
        if not move.held and move.to != card.state:
            mismatch[card.id] = {"says": STAGE[move.to].replace("_", " "), "why": move.why[:200]}
    async with db.write() as c:
        await truth._put(c, STATE_KEY, {"at": at, "checked": checked, "mismatch": mismatch})  # noqa: SLF001


async def snapshot(db: Database) -> dict[str, Any]:
    """The last whole pass ({} while derive is off or before the first), without the cards written to since: the pass did not
    see what they are now."""
    if not ON:
        return {}
    r = await db.fetchone("SELECT value FROM hub_state WHERE key=?", (STATE_KEY,))
    if not r:
        return {}
    snap = json.loads(r["value"])
    since = {
        x["message_id"]
        for x in await db.fetchall(
            "SELECT message_id FROM tasks WHERE updated_at > ?", (snap["at"],)
        )
    }
    snap["checked"] = [i for i in snap["checked"] if i not in since]
    snap["mismatch"] = {i: v for i, v in snap["mismatch"].items() if i not in since}
    return snap


async def replay(db: Database) -> list[tuple[Move, str]]:
    """The dry run: every team card that ever had a branch, derived as if nobody had closed it, with what the same rule would
    have done in time order. Writes nothing."""
    watched = await _watched(db)
    cards = await _cards(db, (*OPEN, "completed", "failed", "canceled"))
    bound = {
        r["task_id"]
        for r in await db.fetchall("SELECT task_id FROM card_branches WHERE task_id IS NOT NULL")
    }
    return [
        (await derive(db, c, watched), await _in_time(db, c.id, watched))
        for c in cards
        if c.id in bound
    ]


def _seconds(stamp: str) -> float:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


async def _moves_of_live(repo: str) -> list[tuple[float, str]]:
    """(when, head) for every move of what is live for `repo`, oldest first, from git's reflog: the live branch, else the deployed
    checkout, else main."""
    where, ref = repo, truth.trunk(repo)
    deploy = truth.DEPLOY_DIR
    if not truth.live_branch(repo) and deploy is not None and (deploy / ".git").exists():
        at = (await truth.git(str(deploy), "rev-parse", "HEAD") or "").strip()
        if at and await truth.git(repo, "cat-file", "-e", f"{at}^{{commit}}") is not None:
            where, ref = str(deploy), "HEAD"
    listed = await truth.git(where, "log", "-g", "--date=unix", "--format=%H %gd", ref) or ""
    out = []
    for line in listed.splitlines():
        sha, _, selector = line.partition(" ")
        out.append((float(selector.rpartition("{")[2].rstrip("}")), sha))
    return out[::-1]


async def _in_time(db: Database, card_id: str, watched: dict[str, Head]) -> str:
    """The rule played forward over the real moves of what is live: at the first one where the card's newest commit (of those the
    hub had heard of by then) was in, did more commits of the card come afterwards? "-": never completed that way."""
    made = await db.fetchone("SELECT created_at FROM messages WHERE id=?", (card_id,))
    assert made is not None  # a card is a message
    born = _seconds(made["created_at"])
    repos = [
        r["repo"]
        for r in await db.fetchall(
            "SELECT DISTINCT repo FROM card_branches WHERE task_id=?", (card_id,)
        )
        if r["repo"] in watched
    ]
    commits: list[tuple[float, str, str]] = []  # (heard of, sha, repo)
    for c in await db.fetchall(
        "SELECT sha, at FROM card_commits WHERE task_id=? ORDER BY at", (card_id,)
    ):
        for repo in repos:
            written = (await truth.git(repo, "log", "-1", "--format=%ct", c["sha"]) or "").strip()
            # older than the card: where a branch was bound, not its work
            if written and float(written) >= born - 60:
                commits.append((_seconds(c["at"]), c["sha"], repo))
                break
    events = sorted(
        [(when, head, repo) for repo in repos for when, head in await _moves_of_live(repo)]
    )
    for when, head, repo in events:
        known = [c for c in commits if c[0] <= when + 1]
        if not known or known[-1][2] != repo or not await landed(repo, known[-1][1], head):
            continue
        later = [c for c in commits if c[0] > when + 1]
        if not later:
            return "ok"
        stamp = [datetime.fromtimestamp(t, UTC).strftime("%d %H:%M") for t in (when, later[0][0])]
        return f"completes {stamp[0]}, reopens {stamp[1]} (UTC)"
    return "-"
