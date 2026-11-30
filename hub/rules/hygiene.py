# pyright: reportOptionalSubscript=false

"""The rule `pipeline_hygiene`, made real by the hub (RULES.md "Enforcement"): the board follows git and the clock, not reminders.

  apply_refs("merged")    cards named by commits that reached main go to review ("merged <sha>")
  apply_refs("deployed")  cards named by commits in a deployed range are complete ("deployed <sha>")
  sweep()                 a card in progress with no update for STALE_S while its assignee is active: one nudge and a violation;
                          more cards in progress than `max_tasks_in_flight` allows: a violation

A card is named by a commit (its hub id in a subject or a `card: <id>` trailer; or the TASK-NNN its title STARTS with, then only
in the team whose folder is the repo). Or its assignee handed it in with its work: the update that moved it to review says
`branch @sha`. Only such a card, while in review and in the repo's own team, follows that commit; a sha mentioned anywhere else
moves nothing. A card that reached main stays in review and is marked "merged"; a deploy completes it. A backlog card moves only
when a commit names its id. A REVIEW card (title "Review ..." or "Re-check ...") that names the reviewed commit in its title ("Review X @sha") is
complete once it is in review and that commit is on main or live: the work it judged has gone in. Without a sha in the title nothing
links it, and it stays. Blocked cards are never moved. Everything is idempotent, works for every team, and does nothing for an assignee whose `pipeline_hygiene` rule is off. Of messages, only the notes of task updates are read, and only for commit ids."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import now
from hub.delivery import receipts
from hub.delivery import tasks as dtasks
from hub.rules import service as rules
from hub.teams import common as cm

STALE_S = 2 * 3600
ACTIVE_S = 20 * 60
EVENTS = {"merged": "review", "deployed": "completed"}
TASK_REF = re.compile(r"(?<![A-Za-z0-9])TASK-\d+[a-z]?(?![A-Za-z0-9])", re.I)
CARD_ID = re.compile(r"(?<![A-Za-z0-9])0[0-9A-HJKMNP-TV-Z]{25}(?![A-Za-z0-9])")
REVIEW_CARD = re.compile(r"\s*(?:review|re-check)\b", re.I)
TRAILER = re.compile(r"^[ \t]*card[ \t]*:[ \t]*(.+)$", re.I | re.M)
# work handed in: "eng3-x @2047c70", "eng3-x@2047c70", "@2047c70". Bare hex is never read.
SHA = re.compile(r"(?P<ref>[\w./-]*)@(?P<sha>[0-9a-f]{7,40})(?![0-9A-Za-z])")
# "off main @395a1a2": where the work started from, not the work
BASE = re.compile(r"(?:\b(?:off|base|from|main|onto)\s*)$", re.I)
OPEN = (
    "SELECT t.message_id AS id, t.state, COALESCE(t.title, '') AS title, t.team_id, t.assignee_id, m.home_dir,"
    " (SELECT 1 FROM task_blockers b WHERE b.task_id=t.message_id AND b.resolved_at IS NULL) AS blocked"
    " FROM tasks t JOIN teams m ON m.id=t.team_id WHERE t.state IN ('submitted','working','input_required','review')"
)


@dataclass
class Applied:
    moved: list[str] = field(default_factory=list)
    marked: list[str] = field(default_factory=list)  # already in review: noted as merged
    skipped: list[str] = field(default_factory=list)  # "<ref>: why"


def refs_in(subjects: list[str]) -> tuple[list[str], list[str]]:
    """(card ids, TASK-NNN refs) named in commit subjects (a merge commit's subject carries the branch name)."""
    ids = dict.fromkeys(i for s in subjects for i in CARD_ID.findall(s))
    tasks = dict.fromkeys(r.upper() for s in subjects for r in TASK_REF.findall(s))
    return list(ids), list(tasks)


def trailer_ids(messages: list[str]) -> list[str]:
    """Card ids on `card: <id>` lines of commit messages (a merge message written by the lead)."""
    return list(
        dict.fromkeys(
            i for m in messages for line in TRAILER.findall(m) for i in CARD_ID.findall(line)
        )
    )


def shas_in(note: str, result_ref: str = "") -> list[str]:
    """The commits a hand-in names as its work: the ones written with "@" (never a base such as "off main @..."), and a result_ref
    that is a commit id itself. A commit id may be all letters ("febfbaf"): only git can say whether it is one."""
    found = [
        m["sha"]
        for text in (note, result_ref)
        for m in SHA.finditer(text)
        if m["ref"] != "main" and not BASE.search(text[: m.start()])
    ]
    if re.fullmatch(r"[0-9a-f]{7,40}", result_ref.strip()):
        found.append(result_ref.strip())
    return list(dict.fromkeys(found))


async def _handed_in(db: Database, cards: list[Any]) -> dict[str, list[str]]:
    """Per card, the commits named by its assignee's NEWEST move to review (a later hand-in supersedes, also when it names none)."""
    if not cards:
        return {}
    assignee = {c["id"]: c["assignee_id"] for c in cards}
    marks = ",".join("?" * len(assignee))
    rows = await db.fetchall(
        "SELECT sender_id, data FROM messages WHERE kind='task_update'"
        f" AND json_extract(data, '$.task') IN ({marks}) ORDER BY rowid",  # noqa: S608 (fixed text)
        tuple(assignee),
    )
    out: dict[str, list[str]] = {}
    for r in rows:
        d = json.loads(r["data"] or "{}")
        if d.get("state") == "review" and r["sender_id"] == assignee.get(d.get("task")):
            out[d["task"]] = shas_in(str(d.get("note") or ""), str(d.get("result_ref") or ""))
    # PIPELINE-TRUTH B: a hand-in that names no commit is its bound branches' tips (all of them must have landed)
    bound = await db.fetchall(
        f"SELECT task_id, tip FROM card_branches WHERE task_id IN ({marks})",  # noqa: S608 (fixed text)
        tuple(assignee),
    )
    tips: dict[str, list[str]] = {}
    for r in bound:
        tips.setdefault(r["task_id"], []).append(r["tip"])
    return {**out, **{i: t for i, t in tips.items() if not out.get(i)}}


def _landed(shas: list[str], fresh: set[str], reached: set[str]) -> bool:
    """Every named commit is (unambiguously) in the new head, and at least one of them only just got there."""
    full = [[c for c in reached if c.startswith(s)] for s in shas]
    return bool(shas) and all(len(f) == 1 for f in full) and any(f[0] in fresh for f in full)


async def _mark_merged(db: Database, card_id: str, note: str) -> bool:
    """A card already in review whose work reached main: say so on it, once."""
    said = await db.fetchone(
        "SELECT 1 FROM messages WHERE kind='task_update' AND sender_id='system' AND json_extract(data, '$.task')=?"
        " AND json_extract(data, '$.note')=?",
        (card_id, note),
    )
    if said:
        return False
    async with db.write() as c:
        await dtasks._record_update(c, card_id, "system", "review", note, None)
    return True


async def _said_merged(db: Database, card_id: str) -> bool:
    return (
        await db.fetchone(
            "SELECT 1 FROM messages WHERE kind='task_update' AND sender_id='system' AND json_extract(data, '$.task')=?"
            " AND json_extract(data, '$.note') LIKE 'merged %'",
            (card_id,),
        )
        is not None
    )


async def _verdicts(db: Database, ids: list[str]) -> dict[str, str | None]:
    if not ids:
        return {}
    rows = await db.fetchall(
        f"SELECT task_id, verdict FROM card_reviews WHERE task_id IN ({','.join('?' * len(ids))})",  # noqa: S608
        tuple(ids),
    )
    return {r["task_id"]: r["verdict"] for r in rows}


def _reviewed(cards: list[Any], reached: set[str]) -> set[str]:
    """The review cards (already in review) whose every commit named in the title is in the new head. Not necessarily new in it: a
    verdict handed in after the merge is just as finished."""
    return {
        c["id"]
        for c in cards
        if REVIEW_CARD.match(c["title"]) and _landed(shas_in(c["title"]), reached, reached)
    }


def _is_repo(home: str | None, repo: str) -> bool:
    return bool(home and repo) and os.path.realpath(str(home)) == os.path.realpath(repo)


def _match(cards: list[Any], subjects: list[str], repo: str) -> list[Any]:
    ids, task_refs = refs_in(subjects)
    chosen: dict[str, Any] = {c["id"]: c for c in cards if c["id"] in ids}
    for ref in task_refs:
        # the card is ABOUT that task (its title starts with the number), in the team whose folder is this repo, and was started
        starts = re.compile(rf"\s*{re.escape(ref)}(?![A-Za-z0-9-])", re.I)
        for c in cards:
            if (
                starts.match(c["title"])
                and c["state"] != "submitted"
                and _is_repo(c["home_dir"], repo)
            ):
                chosen[c["id"]] = c
    return list(chosen.values())


async def _follows_rule(db: Database, agent_id: str | None) -> bool:
    return agent_id is None or bool(await rules.value(db, agent_id, "pipeline_hygiene"))


async def apply_refs(
    db: Database,
    state: Any,
    event: str,
    sha: str,
    subjects: list[str],
    repo: str = "",
    *,
    messages: list[str] | None = None,
    fresh: set[str] | None = None,
    reached: set[str] | None = None,
    remark: bool = True,
    any_team: bool = False,
) -> Applied:
    """Move the open cards that the commits name (`subjects`, full `messages` for trailers) or that name one of the commits
    themselves: `fresh` is what just reached main or went live, `reached` everything the new head contains. `state` (the running
    app) may be None: the admin CLI has no live listeners."""
    new = EVENTS[event]
    note = f"{event} {sha[:12]}"
    out = Applied()
    from hub.teams import derive

    # PIPELINE-DERIVE: a card whose own branch git can follow has one writer, derive.run: no mention or hand-in moves it
    theirs = await derive.covered(db)
    cards = [c for c in await db.fetchall(OPEN) if c["id"] not in theirs]
    chosen = {c["id"]: c for c in _match(cards, subjects, repo)}
    trailed = trailer_ids(messages or [])
    chosen |= {c["id"]: c for c in cards if c["id"] in trailed}
    # any_team: a repository with a live branch is no team's folder, and its cards are those whose commits are in it
    waiting = {
        c["id"]: c
        for c in cards
        if c["state"] == "review" and (any_team or _is_repo(c["home_dir"], repo))
    }
    for card_id, shas in (await _handed_in(db, list(waiting.values()))).items():
        if fresh and _landed(shas, fresh, reached or fresh):
            chosen[card_id] = waiting[card_id]
    reviewed = _reviewed(list(waiting.values()), reached or set())
    chosen |= {i: waiting[i] for i in reviewed}
    # PIPELINE-TRUTH C: a card with a reviewer is completed only after APPROVE; approved work already deployed is finished
    if event == "deployed":
        approved = [
            waiting[i] for i, v in (await _verdicts(db, list(waiting))).items() if v == "APPROVE"
        ]
        for card_id, shas in (await _handed_in(db, approved)).items():
            if _landed(shas, reached or set(), reached or set()):
                chosen[card_id] = waiting[card_id]
    # every chosen card, however it was found (hand-in, id, trailer, title): one in another repository or state is held too
    verdicts = await _verdicts(db, list(chosen))
    for card in chosen.values():
        done = "completed" if card["id"] in reviewed else new
        if card["blocked"]:
            out.skipped.append(f"{card['id']}: blocked")
            continue
        if not await _follows_rule(db, card["assignee_id"]):
            continue
        if card["id"] in verdicts and verdicts[card["id"]] != "APPROVE":
            if (
                verdicts[card["id"]] == "CHANGES"
            ):  # git moves it nowhere: its assignee hands it in again
                out.skipped.append(f"{card['id']}: changes asked")
                continue
            if done == "completed":
                out.skipped.append(f"{card['id']}: waiting for its reviewer")
                continue
        if card["state"] == done:
            # a repeating sweep (remark=False) says "merged" once per card, not again for every new head of main
            if (
                event == "merged"
                and (remark or not await _said_merged(db, card["id"]))
                and await _mark_merged(db, card["id"], note)
            ):
                out.marked.append(card["id"])
            continue
        async with db.write() as c:
            cur = await c.execute(
                "UPDATE tasks SET state=?, updated_at=?, blocked_since=NULL WHERE message_id=? AND state=?",
                (done, now(), card["id"], card["state"]),
            )
            if cur.rowcount != 1:
                continue  # someone moved it in the meantime: theirs stands
            await audit(
                c,
                "system",
                "task.stage",
                card["id"],
                {"from": card["state"], "to": done, "note": note, "by": "git"},
            )
            posted = await dtasks._record_update(c, card["id"], "system", done, note, None)
        out.moved.append(card["id"])
        if state is not None:
            await dtasks._announce(db, state.notifier, "system", posted)
            stage = "review" if done == "review" else "complete"
            await cm.emit(
                state,
                db,
                "task.stage",
                {"task_id": card["id"], "team_id": card["team_id"], "stage": stage, "from_stage": None,
                 "assignee_id": card["assignee_id"]},
                card["team_id"],
            )  # fmt: skip
    return out


def _iso(at: datetime) -> str:
    return at.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _seconds(stamp: str | None) -> float:
    try:
        return datetime.fromisoformat((stamp or "").replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


async def _noted(db: Database, action: str, card_id: str, since: str) -> bool:
    return await db.fetchone(
        "SELECT 1 FROM audit_log WHERE action=? AND target=? AND at >= ?", (action, card_id, since)
    ) is not None  # fmt: skip


async def _mark(db: Database, action: str, card_id: str, agent_id: str) -> None:
    async with db.write() as c:
        await audit(c, "system", action, card_id, {"agent": agent_id})


async def _nudge(db: Database, state: Any, agent_id: str, ids: list[str]) -> bool:
    from hub.auth import scopes as sc
    from hub.auth.deps import AuthContext
    from hub.limits import get_limits
    from hub.messages import service as messages

    system = AuthContext("system", "system", "owner", "permanent", None, sc.ALL_SCOPES, "system")
    text = (
        f"Pipeline: card(s) {', '.join(ids[:5])} in progress with no update for over 2 hours. Move each to what is true now "
        "(review, complete, block_task), or write_handoff if you are still on it."
    )
    try:
        sent = await messages.send_dm(
            db,
            system,
            agent_id,
            text,
            data={"kind": "pipeline_stale", "tasks": ids[:5]},
            limits=get_limits(state),
        )
    except Exception:  # noqa: BLE001  (not sent: tried again at the next pass)
        cm.log.warning("stale card nudge failed", extra={"to": agent_id})
        return False
    try:
        await messages.notify_committed(state, db, sent, "system")
    except Exception:  # noqa: BLE001  (the message is stored: never send it twice)
        cm.log.warning("stale card nudge stored, notify failed", extra={"to": agent_id})
    return True


async def sweep(db: Database, state: Any, at: datetime | None = None) -> list[str]:
    """One pass. Returns the agents nudged."""
    from hub.limits import Limits

    if await Limits.is_paused(db):
        return []
    at = at or datetime.now(UTC)
    working = await db.fetchall(
        "SELECT t.message_id AS id, t.assignee_id, t.updated_at, t.claimed_at FROM tasks t JOIN teams m ON m.id=t.team_id"
        " WHERE t.state='working' AND t.assignee_id IS NOT NULL AND m.status='running'"
        " ORDER BY t.assignee_id, t.claimed_at"
    )
    by_agent: dict[str, list[Any]] = {}
    for card in working:
        by_agent.setdefault(card["assignee_id"], []).append(card)
    nudged: list[str] = []
    old = _iso(at - timedelta(seconds=STALE_S))
    for agent_id, cards in by_agent.items():
        if not await _follows_rule(db, agent_id):
            continue
        limit = await rules.value(db, agent_id, "max_tasks_in_flight")
        if isinstance(limit, int) and not isinstance(limit, bool) and len(cards) > limit >= 1:
            newest = cards[-1]
            if not await _noted(db, "task.over_limit", newest["id"], newest["claimed_at"] or ""):
                await rules.record_violation(
                    db, agent_id, "max_tasks_in_flight",
                    f"{len(cards)} cards in progress (limit {limit}); the newest is {newest['id']}", "hub",
                )  # fmt: skip
                await _mark(db, "task.over_limit", newest["id"], agent_id)
        stale = [
            c["id"] for c in cards
            if c["updated_at"] < old and not await _noted(db, "task.stale_nudge", c["id"], c["updated_at"])
        ]  # fmt: skip
        if (
            not stale
            or at.timestamp() - _seconds(await receipts.activity_at(db, agent_id)) >= ACTIVE_S
        ):
            continue
        if await _nudge(db, state, agent_id, stale):
            for card_id in stale:
                await _mark(db, "task.stale_nudge", card_id, agent_id)
                await rules.record_violation(
                    db,
                    agent_id,
                    "pipeline_hygiene",
                    f"card {card_id} had no update for over 2 hours",
                    "hub",
                )
            nudged.append(agent_id)
    return nudged
