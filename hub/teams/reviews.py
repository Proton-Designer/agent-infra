"""PIPELINE-TRUTH phase C: the review is on the work card, not a card of its own.

move_task(review, reviewer=...) asks; `hub-card verdict` (or update_task's `verdict`) answers. A card may have a
second reviewer (second_reviewer=...): both are asked, it takes the APPROVE of both, and CHANGES of one sends it back. Only a named reviewer or the
owner answers, never the assignee. A verdict is about one commit (card_reviews row card+sha; the row with sha '' is the card's
current state): APPROVE of a commit that is no longer the card's tip approves nothing newer. CHANGES sends the card back to In progress (also when the work is already on main: it stays open), or to the backlog when nobody holds it any more, and its lead is told. A card with a
reviewer is completed by git only after APPROVE (hub/rules/hygiene.py).

NIGHT-13: a `same: <the defect>` line in a CHANGES on a later round says the defect was there the round before. The card then keeps its
holder and is blocked on the team's lead, so there is no third try by itself. A lead's own card only shows it on its chip.

One more thing counts as a verdict: the team's lead ships the card (`shipped`, sent by foundry/ship after the merge and the check).

A verdict on a card that is finished by then is recorded and moves nothing; CHANGES is told to the team's lead (hub.teams.late). Nobody
is asked to review a finished card."""

from __future__ import annotations

import re
from typing import Any

from hub.auth.deps import AuthContext
from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import now
from hub.delivery import tasks as dtasks
from hub.delivery.reminders import FINISHED
from hub.gates import evidence
from hub.gates import service as gates
from hub.limits import get_limits
from hub.messages import system_posts
from hub.rooms.errors import HubError
from hub.rules import hygiene
from hub.teams import approval, authorship, derive, late, truth
from hub.teams import common as cm

VERDICTS = ("APPROVE", "CHANGES")
SAID_MAX = 4000  # the reviewer's 2000 and the recorded `ran:` lines put in front: neither pushes the other out
SHA = re.compile(r"[0-9a-f]{7,40}")
SAME = re.compile(r"^[ \t]*[-*]?[ \t]*same[ \t]*:[ \t]*([^<\s].*)$", re.I | re.M)
SEATS = {
    1: "card_reviews",
    2: "card_second_reviews",
}  # the card's reviewer, and the second one; read both as `both_card_reviews`
KIND = re.compile(
    r"^[ \t]*[-*]?[ \t]*kind[ \t]*:[ \t]*([a-z][a-z-]{1,39})[ \t]*$", re.I | re.M
)  # of a CHANGES
# the words for it: hub_teams/assets/hub_card.py offers them, hub/machines/lessons.py has what a card's title says for each
KINDS = ("check-was-red", "alarm-repeats", "request-hidden", "says-done", "no-limit", "right-too-wide", "test-proves-nothing", "other")  # fmt: skip
CHECK = re.compile(
    r"^[ \t]*[-*]?[ \t]*check[ \t]*:[ \t]*(\S.*?)[ \t]*$", re.I | re.M
)  # of a CHANGES
CHECK_WORDS = 12  # the check that would have caught it, in a few words; kept in the audit row, never put on a card
NOT_NAMED = "not-named"  # no word, or none of these: the verdict counts all the same
NO_DEFECT = ("none", "no", "n/a", "na", "-")  # "same: none" says there is no such defect
NOBODY = "none"  # second_reviewer=none: the card has one reviewer again


def on() -> None:
    if not truth.ON:
        raise HubError(404, "reviews on the card are off (HUB_PIPELINE_TRUTH)")


async def check_reviewer(db: Database, team_id: str, assignee: str | None, reviewer: str) -> None:
    on()
    if reviewer == assignee:
        raise HubError(422, "the assignee cannot review their own card")
    if not await cm.member_of(db, team_id, reviewer):
        raise HubError(422, "the reviewer must be an active member of the card's team")


async def named(db: Database, task_id: str) -> list[Any]:
    """The card's reviewers, one or two, each with what they say now (verdict None: waited for)."""
    return await db.fetchall(
        "SELECT seat, reviewer_id, requested_at, verdict, verdict_by, verdict_at, named_by FROM both_card_reviews WHERE task_id=? AND sha='' ORDER BY seat",
        (task_id,),
    )


def _pending(r: Any) -> bool:
    """Asked, and not answered (an APPROVE that new work cleared was answered: ask again)."""
    return r["verdict"] is None and r["requested_at"] != ""


async def pending(db: Database, task_id: str, reviewer: str) -> bool:
    """This reviewer has already been asked and has not answered."""
    return any(r["reviewer_id"] == reviewer and _pending(r) for r in await named(db, task_id))


async def waiting_on(db: Database, task_id: str) -> list[str]:
    """The named reviewers whose verdict is still waited for."""
    return [r["reviewer_id"] for r in await named(db, task_id) if r["verdict"] is None]


def _seated(now: dict[int, str], reviewer: str | None, second: str | None) -> dict[int, str]:
    """Who sits where after naming. `reviewer` alone takes the first place, as with one reviewer, and leaves the second one; somebody who
    has a place keeps it."""
    if second is None:
        return now if reviewer is None or reviewer in now.values() else {**now, 1: reviewer}
    if second == NOBODY:
        first = reviewer or now.get(1) or now.get(2)
        return {1: first} if first else {}
    first = reviewer or now.get(1)
    if first == second:
        raise HubError(
            422, f"{second} is the card's reviewer already: the second one is somebody else"
        )
    out = {seat: who for seat, who in now.items() if who in (first, second)}
    for who in (first, second):
        if who and who not in out.values():
            out[next(seat for seat in SEATS if seat not in out)] = who
    return out


# ---- two were asked for, so two answer: no path leaves fewer verdicts, but by whoever may decide that
async def _decides(db: Database, ctx: AuthContext, task_id: str, assignee: str | None) -> bool:
    """Ayman, and the team's lead on a card that is not their own."""
    if cm.is_owner(ctx):
        return True
    return ctx.agent_id != assignee and await db.fetchone(
        "SELECT 1 FROM tasks t JOIN teams g ON g.id=t.team_id AND g.lead_agent_id=? JOIN team_members m ON m.team_id=g.id"
        " AND m.agent_id=g.lead_agent_id AND m.removed_at IS NULL WHERE t.message_id=?",
        (ctx.agent_id, task_id),
    ) is not None  # fmt: skip


def _loses(now: list[Any], seats: dict[int, str]) -> str:
    """Of a card with two reviewers: the one this naming takes away ("" = both stay, or only the first one is replaced)."""
    if len(now) < 2:
        return ""
    if now[1]["reviewer_id"] not in seats.values():
        return now[1]["reviewer_id"]
    return now[0]["reviewer_id"] if len(seats) < 2 else ""


async def _keeps_both(
    db: Database, ctx: AuthContext, task_id: str, assignee: str | None, now: list[Any], seats: dict[int, str]
) -> None:  # fmt: skip
    if not (who := _loses(now, seats)) or await _decides(db, ctx, task_id, assignee):
        return
    if ctx.agent_id != assignee and now[1]["named_by"] == ctx.agent_id:
        return
    raise HubError(
        403,
        f"{who} was asked to review this card beside {next(x['reviewer_id'] for x in now if x['reviewer_id'] != who)}: "
        "the team's lead, Ayman or whoever asked for a second reviewer takes that back, never the card's assignee",
    )


async def not_by_a_reviewer(db: Database, ctx: AuthContext, task_id: str, taker: str) -> None:
    """Whoever takes a card over reviews it no more. One of two reviewers does not take it on their own word: a verdict would be lost."""
    row = await db.fetchone("SELECT assignee_id FROM tasks WHERE message_id=?", (task_id,))
    if len(two := await named(db, task_id)) < 2 or taker not in [x["reviewer_id"] for x in two]:
        return
    if not await _decides(db, ctx, task_id, row["assignee_id"] if row else None):
        raise HubError(409, f"{taker} is one of the two reviewers of this card: the team's lead decides who else takes it")  # fmt: skip


async def not_before_both(db: Database, ctx: AuthContext, task_id: str) -> None:
    """A card with two reviewers is not completed by hand by its assignee before both approved."""
    two = await named(db, task_id)
    row = await db.fetchone("SELECT assignee_id FROM tasks WHERE message_id=?", (task_id,))
    if len(two) < 2 or await _decides(db, ctx, task_id, row["assignee_id"] if row else None):
        return
    if lacks := [a.reviewer for a in await approval.asked(db, task_id) if a.verdict != "APPROVE"]:
        raise HubError(409, f"this card needs both verdicts first: not yet the APPROVE of {' and '.join(lacks)}")  # fmt: skip


async def check_named(
    db: Database, ctx: AuthContext, task_id: str, team_id: str, assignee: str | None, reviewer: str | None, second: str | None
) -> None:  # fmt: skip
    """Refused before anything moves."""
    for who in (reviewer, second):
        if who and who != NOBODY:
            await check_reviewer(db, team_id, assignee, who)
    if second:
        on()
        now = await named(db, task_id)
        seats = _seated({r["seat"]: r["reviewer_id"] for r in now}, reviewer, second)
        await _keeps_both(db, ctx, task_id, assignee, now, seats)


async def request(
    db: Database,
    ctx: AuthContext,
    task_id: str,
    reviewer: str | None,
    second: str | None = None,
    *,
    again: bool = True,
) -> list[str]:
    """Name the card's reviewer, its second one (`NOBODY`: it has none any more), or both. Returns whom to ask. `again`: the card is
    handed in with this, so it is a new question to everybody whose answer is missing; without it, asked once is asked."""
    actor = ctx.agent_id
    given = [who for who in (reviewer, second) if who and who != NOBODY]
    async with db.write() as c:
        async with c.execute(
            "SELECT state, assignee_id FROM tasks WHERE message_id=?", (task_id,)
        ) as cur:
            row = await cur.fetchone()
        if row is not None and row["state"] in FINISHED:
            raise HubError(409, f"the card is {row['state']}: there is nothing to review on it")
        if row is not None and row["assignee_id"] in given:  # it was given to them meanwhile
            raise HubError(409, "the assignee cannot review their own card")
        before = await named(db, task_id)
        rows = {r["reviewer_id"]: r for r in before}
        was = {r["seat"]: who for who, r in rows.items()}
        seats = _seated(was, reviewer, second)
        holder = row["assignee_id"] if row is not None else None
        await _keeps_both(db, ctx, task_id, holder, before, seats)  # as it is now
        moved = was.get(2) is not None and seats.get(1) == was[2]
        if moved:  # the first one leaves and the second one stays, with what they said
            await c.execute("DELETE FROM card_reviews WHERE task_id=?", (task_id,))
            await c.execute(
                "INSERT INTO card_reviews(task_id, sha, reviewer_id, requested_at, verdict, verdict_by, verdict_at) SELECT task_id, sha,"
                " reviewer_id, requested_at, verdict, verdict_by, verdict_at FROM card_second_reviews WHERE task_id=?",
                (task_id,),
            )
        if 2 not in seats:
            await c.execute("DELETE FROM card_second_reviews WHERE task_id=?", (task_id,))
        ask = []
        for seat, who in seats.items():
            has = rows.get(who)
            if who not in given:
                if again and given and has is not None and has["verdict"] is None:
                    ask.append(who)  # the same question, to be answered now
                continue
            if has is not None and ((_pending(has) and not again) or (moved and has["verdict"])):
                continue
            await c.execute(
                f"INSERT INTO {SEATS[seat]}(task_id, reviewer_id, requested_at) VALUES (?,?,?)"  # noqa: S608 (fixed names)
                " ON CONFLICT(task_id, sha) DO UPDATE SET reviewer_id=excluded.reviewer_id, requested_at=excluded.requested_at,"
                " verdict=NULL, verdict_by=NULL, verdict_at=NULL",
                (task_id, who, now()),
            )
            ask.append(who)
            if (
                seat == 2
            ):  # what the card's own assignee asked for is not theirs to take back either
                await c.execute(
                    "UPDATE card_second_reviews SET named_by=? WHERE task_id=? AND sha=''",
                    ("" if actor == holder else actor, task_id),
                )
            await audit(c, actor, "task.review.request", task_id, {"reviewer": who})
        if second and (gone := [who for who in was.values() if who not in seats.values()]):
            await audit(c, actor, "task.review.request", task_id, {"no_longer": gone})
    return ask


async def verdicts(db: Database, ctx: AuthContext, task_id: str) -> list[dict[str, Any]]:
    """Every row of a card the caller may see: {"sha", "reviewer", "verdict", "by"}."""
    from hub.teams import pipeline

    await pipeline._load(db, ctx, task_id)  # noqa: SLF001  404 for a card that is not the caller's to see
    rows = await db.fetchall(
        "SELECT sha, reviewer_id, verdict, verdict_by FROM both_card_reviews WHERE task_id=? ORDER BY seat, sha",
        (task_id,),
    )
    return [
        {
            "sha": r["sha"],
            "reviewer": r["reviewer_id"],
            "verdict": r["verdict"],
            "by": r["verdict_by"],
        }
        for r in rows
    ]


def words(reviews: list[dict[str, Any]]) -> list[str]:
    """What the card says of its reviewers (`reviews` as the pipeline puts them on it): who has answered, and who is waited for."""
    out = []
    for r in reviews:
        who, by = r["reviewer"], r["by"]
        if r["verdict"] is None:
            out.append(f"waits for the review of {who}")
        else:
            said = "approved" if r["verdict"] == "APPROVE" else "asked for changes"
            out.append(f"{by} {said}" + (f", for {who}" if by != who else ""))
    return out


def ask_line(task_id: str, title: str, other: str = "") -> str:
    return (
        f"Review card {task_id}: {title}\nVerdict on that card: `hub-card verdict {task_id} APPROVE|CHANGES <review-file>` "
        "(the file names the commit as @sha and what you re-ran). No review card of your own."
        + (f" {other} reviews it too: the card needs both verdicts." if other else "")
    ) + (f" In the note, {evidence.RAN_HOW}." if gates.ON else "")


async def waiting(db: Database, agent_id: str, *, asked_only: bool = False) -> list[Any]:
    """Cards in review that wait for this agent's verdict (the session-start brief). `asked_only`: not a seat whose APPROVE
    new work cleared and whose holder nobody has asked again."""
    asked = " AND r.requested_at!=''" if asked_only else ""
    return await db.fetchall(
        "SELECT r.task_id AS id, COALESCE(t.title, '') AS title FROM both_card_reviews r JOIN tasks t ON t.message_id=r.task_id"
        " LEFT JOIN teams g ON g.id=t.team_id WHERE r.sha='' AND r.reviewer_id=? AND r.verdict IS NULL AND t.state='review'"
        " AND COALESCE(g.status, '') != 'archived'"
        " AND NOT EXISTS (SELECT 1 FROM task_blockers b WHERE b.task_id=t.message_id AND b.resolved_at IS NULL)"
        f"{asked} ORDER BY r.requested_at LIMIT 5",
        (agent_id,),
    )


async def _judged(db: Database, task_id: str, given: str, note: str) -> tuple[str, str]:
    """(the commit this verdict is about, the card's tip). The commit: as given, else the note's first `@sha`, else the tip.
    Written in full when a bound commit of the card starts with it."""
    given = given.strip().lower()
    if given and not SHA.fullmatch(given):
        raise HubError(422, "sha: 7 to 40 hex characters")
    tip = await approval.current_tip(db, task_id)
    said = given or next(iter(hygiene.shas_in(note)), "") or tip
    full = await db.fetchone(
        "SELECT sha FROM card_commits WHERE task_id=? AND instr(sha, ?) = 1 LIMIT 1",
        (task_id, said),
    )
    return (full["sha"] if said and full else said), tip


async def _write(
    c: Any, task_id: str, seat: int, keys: list[str], reviewer: str, value: str, by: str, ts: str
) -> None:
    for key in keys:
        await c.execute(
            f"INSERT INTO {SEATS[seat]}(task_id, sha, reviewer_id, requested_at, verdict, verdict_by, verdict_at)"  # noqa: S608
            " VALUES (?,?,?,?,?,?,?) ON CONFLICT(task_id, sha) DO UPDATE SET reviewer_id=excluded.reviewer_id, verdict=excluded.verdict,"
            " verdict_by=excluded.verdict_by, verdict_at=excluded.verdict_at",
            (task_id, key, reviewer, ts, value, by, ts),
        )


async def _put(c: Any, task_id: str, state: str, ts: str, others: list[Any]) -> None:
    """Put the card in `state` with a verdict. A card that comes to review clears what was said of it (it is a new hand-in); nothing new is
    handed in here, so what the other reviewer (`others`) said of the same work stays."""
    await c.execute(
        "UPDATE tasks SET state=?, updated_at=? WHERE message_id=?", (state, ts, task_id)
    )
    for r in others:
        await c.execute(
            f"UPDATE {SEATS[r['seat']]} SET verdict=?, verdict_by=?, verdict_at=? WHERE task_id=? AND sha=''",  # noqa: S608
            (r["verdict"], r["verdict_by"], r["verdict_at"], task_id),
        )


def defects(note: str) -> str:
    """The defects the reviewer names as there before, each once. ("<...>" is the format being quoted, not a defect.)"""
    said = (x.strip() for x in SAME.findall(note))
    return "; ".join(dict.fromkeys(x for x in said if x.rstrip(".").lower() not in NO_DEFECT))[:300]


async def _again(c: Any, task_id: str, reviewer: str, judged: str, handed_in: bool) -> bool:
    """A later round of a card that was sent back: handed in again, or another commit than every one sent back. Not after this reviewer's
    own APPROVE since: then the two are not in a row."""
    async with c.execute(
        "SELECT agent_id, json_extract(detail,'$.verdict') AS verdict, json_extract(detail,'$.sha') AS sha FROM audit_log"
        " WHERE target=? AND action='task.review.verdict' ORDER BY rowid",
        (task_id,),
    ) as cur:
        rows = await cur.fetchall()
    back = {r["sha"] for r in rows if r["verdict"] == "CHANGES"}
    mine = [r["verdict"] for r in rows if r["agent_id"] == reviewer]
    if not back or mine[-1:] == ["APPROVE"]:
        return False
    return handed_in or bool(judged and judged not in back)


async def verdict(
    db: Database,
    state: Any,
    ctx: AuthContext,
    task_id: str,
    value: str,
    note: str | None,
    sha: str = "",
) -> dict[str, Any]:
    from hub.teams import blockers, pipeline

    asked = await named(db, task_id)
    if not asked:
        on()  # with the flag off, a card that was already asked for can still be answered: git holds it until then
    value = (value or "").strip().upper()
    if value not in VERDICTS:
        raise HubError(422, f"verdict one of {VERDICTS}")
    note = (note or "").strip()
    if not note or len(note) > 2000:
        raise HubError(422, "a verdict needs a note: what you re-ran (at most 2000 characters)")
    r, team = await pipeline._load(db, ctx, task_id)  # noqa: SLF001
    cm.need_tasks(ctx)
    if r["assignee_id"] == ctx.agent_id:
        raise HubError(403, "you cannot give the verdict on your own card")
    refused = HubError(
        403,
        "only the card's named reviewer or the owner gives a verdict (the assignee names one: "
        "move_task(review, reviewer=...))",
    )
    if not (cm.is_owner(ctx) or any(x["reviewer_id"] == ctx.agent_id for x in asked)):
        raise refused
    await get_limits(state).guard_paused(db, ctx)
    warning = ""
    own = note  # what the reviewer wrote: the commit judged is read from it, never from a recorded command's words
    if not cm.is_owner(ctx):  # EVIDENCE-GATES P5: refused before anything is written
        note = await evidence.fill(db, ctx.agent_id, task_id, note)
        warning = await evidence.on_verdict(db, state.notifier, ctx.agent_id, task_id, note)
    judged, tip = await _judged(db, task_id, sha or "", own)
    stale = bool(tip) and not tip.startswith(judged)  # APPROVE of an older commit covers it only
    current = value == "CHANGES" or not stale  # does it change the card's own state?
    ts = now()
    new = "working" if value == "CHANGES" else "review"
    said = f"{value}: {note}"[:SAID_MAX]
    posted, told, moved, to, his = None, None, False, "", ""
    lead, told_to = team["lead_agent_id"], None
    waited: list[str] = []
    against = None
    same = defects(own) if value == "CHANGES" else ""
    twice, stuck, boss = False, False, None  # boss: (lead, their room, seq) of the note to the lead
    async with db.write() as c:
        # the state as it is now: the card may have been finished while the verdict was being checked
        async with c.execute(
            "SELECT t.state, t.assignee_id, EXISTS (SELECT 1 FROM task_blockers b WHERE b.task_id=t.message_id AND b.resolved_at IS NULL) AS waits"
            " FROM tasks t WHERE t.message_id=?",
            (task_id,),
        ) as cur:
            card = await cur.fetchone()
        assert card is not None  # it was just read, and a card is never deleted
        before = card["state"]
        finished = before in FINISHED
        asked = await named(db, task_id)
        # Ayman's word stands for every reviewer; anybody else speaks for themselves
        mine = [x for x in asked if cm.is_owner(ctx) or x["reviewer_id"] == ctx.agent_id]
        if not (mine or cm.is_owner(ctx)):
            raise refused  # somebody else was named meanwhile
        others = [x for x in asked if x not in mine]
        if value == "APPROVE" and current and not finished:
            waited = [x["reviewer_id"] for x in others if x["verdict"] is None]
        holder = card["assignee_id"]  # who has it now: gone since it was handed in = nobody
        if new == "working" and not holder and not finished:
            new = "submitted"
            said = f"{said}\n(nobody holds this card any more: back to the backlog)"
        if not finished:
            if card["waits"] and before in ("review", "working"):
                raise HubError(
                    409, "the card is blocked: unblock it first, then the verdict can be given"
                )
            if before not in ("review", "working"):
                raise HubError(
                    409,
                    f"the card is in {pipeline.stage_of(before, False)}, with nothing handed in: a verdict needs work in progress or in review",
                )
            if before == "working" and new == "review" and not current:
                new = before  # APPROVE of an older commit than the tip: the work after it was not handed in, the card stays in progress
            if before == "working":
                against = next((x["verdict_by"] for x in others if x["verdict"] == "CHANGES"), None)
            if new == "review" and against:
                new = before  # the other reviewer sent it back: that stands until it is handed in again
                said = f"{said[: SAID_MAX - 200]}\n({against} asked for changes, and that stands: the card stays in progress)"
            # CARD-TRUTH B4: a verdict on a card in progress puts it in review (APPROVE) itself
            moved = before != new
            if moved and new == "review":
                said = f"{said}\n(moved to review by this verdict)"[:SAID_MAX]
            if waited:
                said = f"{said[: SAID_MAX - 200]}\n(still waited for: the verdict of {waited[0]})"
            twice = bool(same) and await _again(c, task_id, ctx.agent_id, judged, before == "review")  # fmt: skip
            stuck = twice and new == "working" and lead != holder and await blockers.alive(db, lead)
            if stuck:
                new, moved = "input_required", True
                head = f"{value}: SAME DEFECT TWICE, do not start another try: the card waits for {lead}."
                said = f"{head}\n{said.removeprefix(f'{value}: ')}"[:SAID_MAX]
            await _put(c, task_id, new, ts, others)
            if stuck:
                why = f"{blockers.SAME_TWICE}{same}"
                await c.execute(
                    "UPDATE tasks SET blocked_since=? WHERE message_id=?", (ts, task_id)
                )
                await blockers.open_row(c, task_id, ctx.agent_id, ("agent", lead), why, (None, None), ts, told=True)  # fmt: skip
                await audit(c, ctx.agent_id, "task.block", task_id, {"on_kind": "agent", "on_id": lead, "reason": why})  # fmt: skip
                text = f"Your turn: card {task_id} is blocked on you, {why}. {holder} holds it and starts no third try: unblock, reassign or split it."  # fmt: skip
                boss = (lead, *await system_posts.insert_agent(c, lead, text, {"kind": "same_defect", "cards": [task_id]}))  # fmt: skip
        # '' = the card's current state; the commit's own row is what was said about it, kept
        keys = ([""] if current else []) + ([judged] if judged else [])
        for seat, who in [(x["seat"], x["reviewer_id"]) for x in mine] or [(1, ctx.agent_id)]:
            await _write(c, task_id, seat, keys, who, value, ctx.agent_id, ts)
        detail = {"verdict": value, "sha": judged} | ({"same": same} if same else {})
        if value == "CHANGES":  # what comes back gets a card (hub.machines.lessons)
            kind = KIND.search(note or "")
            detail["kind"] = kind[1].lower() if kind and kind[1].lower() in KINDS else NOT_NAMED
            if check := CHECK.search(note or ""):
                detail["check"] = " ".join(check[1].split()[:CHECK_WORDS])[:160]
        await audit(c, ctx.agent_id, "task.review.verdict", task_id, detail | ({"same_twice": True} if twice else {}))  # fmt: skip
        if finished:
            await late.keep_in(c, ctx.agent_id, task_id, before, said)
            if value == "CHANGES" and cm.is_owner(ctx):
                his = late.his_words(task_id, before, judged, own)
                to = await late.reader(c, task_id, ctx.agent_id)
                if to and await late.told(c, task_id, ctx.agent_id, to, his):
                    to = ""
            elif value == "CHANGES":
                told = await late.changes(c, task_id, before, ctx.agent_id, judged, own)
        else:
            if moved:
                detail = {"from": before, "to": new, "note": said}
                await audit(c, ctx.agent_id, "task.stage", task_id, detail)
            told_to = (
                holder or (lead if value == "CHANGES" and lead != ctx.agent_id else None)
            )  # gets the same text as a direct message (below): one line of this update is enough there
            posted = await dtasks._record_update(  # noqa: SLF001
                c,
                task_id,
                ctx.agent_id,
                new,
                said,
                None,
                extra={"told": told_to} if told_to else None,
            )
    if posted is None:
        if to and not await pipeline._dm(db, state, ctx, to, his, {"kind": "late_changes", "card": task_id}, wrote=True):  # noqa: SLF001  # fmt: skip
            async with (
                db.write() as c
            ):  # it could not go as his message: not lost, the hub quotes him
                told = await late.changes(c, task_id, before, ctx.agent_id, judged, own)
        elif to:
            told = (to, "", 0)
        return await _late(state, task_id, value, before, judged, stale, tip, told, warning)
    # the DM goes first: the card's line is then already known to be a second copy when it is pushed (notices._verdict_by_dm)
    if told_to:
        await pipeline._dm(  # noqa: SLF001
            db, state, ctx, told_to, f"{said}\n(task {task_id})",
            {"kind": "task_verdict", "task_id": task_id, "verdict": value, "team_id": team["id"]},
            wrote=True,
        )  # fmt: skip
    await dtasks._announce(db, state.notifier, ctx.agent_id, posted)  # noqa: SLF001
    notifier = getattr(state, "notifier", None)
    if boss and notifier is not None and boss[2] is not None:
        await notifier.publish(boss[1], boss[2], [boss[0]])
    if value == "CHANGES":
        await cm.emit(
            state, db, "task.stage",
            {"task_id": task_id, "team_id": team["id"], "stage": pipeline.stage_of(new, stuck), "from_stage": "review",
             "assignee_id": holder},
            team["id"],
        )  # fmt: skip
    out: dict[str, Any] = {"message_id": task_id, "verdict": value, "state": new, "sha": judged}
    if waited:
        out["waiting_for"] = waited
    if stale:
        warning = f"{warning} {_older(tip, judged)}".strip()
    if value == "APPROVE" and against:
        warning = f"{warning} {against} asked for changes: the card stays in progress until it is handed in again.".strip()
    if new == "submitted":
        warning = f"{warning} Nobody holds this card any more: it is in the backlog, and needs somebody to make the changes.".strip()
    return {**out, "warning": warning} if warning else out


def _older(tip: str, judged: str) -> str:
    return f"the card's tip is now {tip[:12]}: this verdict is about {judged[:12]} only"


async def _late(
    state: Any,
    task_id: str,
    value: str,
    before: str,
    judged: str,
    stale: bool,
    tip: str,
    told: tuple[str, str, int] | None,
    warning: str,
) -> dict[str, Any]:
    """The answer to a verdict on a finished card."""
    parts = [warning, f"the card is already {before}: the verdict is recorded, the card is not moved"]  # fmt: skip
    if told:
        if told[1]:
            await system_posts.published(getattr(state, "notifier", None), *told[1:], told[0])
        parts.append(f"{told[0]} was told what you ask for")
    elif value == "CHANGES":
        parts.append(late.HOW.format(card=task_id))
    if stale:
        parts.append(_older(tip, judged))
    return {
        "message_id": task_id, "verdict": value, "state": before, "sha": judged,
        "warning": ". ".join(p for p in parts if p),
    }  # fmt: skip


# ------------------------------------------------------------------------------------------------ reviewed by shipping
FULL = re.compile(r"[0-9a-f]{40}")
BY_SHIPPING = "reviewed by shipping"
WROTE = "the lead wrote commits of it"
NEVER_TOLD = "the hub was never told who made {}"
# did `lead` make a commit reported for the card, whether or not it is in what was shipped now? The same change under a new id (a rebase of
# somebody else's commit) is not writing it
_WROTE = (
    "SELECT EXISTS (SELECT 1 FROM card_commits k JOIN commit_agents a ON a.sha=k.sha AND a.agent_id=:lead WHERE k.task_id=:card"
    " AND NOT (k.patch_id != '' AND EXISTS (SELECT 1 FROM card_commits o JOIN commit_agents w ON w.sha=o.sha AND w.agent_id != :lead"
    " WHERE o.task_id=k.task_id AND o.patch_id=k.patch_id AND o.at <= k.at))) AS wrote"
)


async def _merge_of(repo: str, commit: str) -> str:
    """The merge on the trunk's own line that brought `commit` ("" when none did, or git does not say)."""
    span = f"{commit}..{truth.trunk(repo)}"
    after = set((await truth.git(repo, "rev-list", "--ancestry-path", span) or "").split())
    line = (await truth.git(repo, "rev-list", "--first-parent", span) or "").split()
    return next((c for c in reversed(line) if c in after), "")  # the oldest that has it


async def _names(repo: str, task_id: str, merge: str, brought: list[str]) -> bool:
    """Does the merge, or a commit it brought, say `card: <id>`?"""
    said = await truth.git(repo, "show", "-s", "--format=%B%x1e", merge, *brought[:50])
    return task_id in hygiene.trailer_ids((said or "").split("\x1e"))


async def _not_others(db: Database, repo: str, base: str, brought: list[str], me: str) -> str:
    """Why the commits that went in on top of `base` are not known to be other people's work ("" = they are). Who made a commit is what the
    commit hook of the session that made it told, for whatever card or none. One nobody told of (no hook, a conflict solved in a rebase)
    could be anybody's, and git's author name says nothing here: the agents of a machine commit under the same one. The same change under
    a new id is the work of whoever made it first (hub.teams.authorship), and a merge that changes nothing itself is nobody's."""
    shown = await truth.git(repo, "rev-list", "--parents", "--no-walk", *brought)
    if shown is None:
        return "git does not say what came in"
    joins = {x.split()[0] for x in shown.splitlines() if len(x.split()) > 2}
    for sha in (x for x in brought if x in joins):
        r = await db.fetchone("SELECT agent_id FROM commit_agents WHERE sha=?", (sha,))
        if r is not None and r["agent_id"] != me:
            continue
        if await truth.git(repo, "diff-tree", "--cc", "--no-commit-id", "-r", sha) != "":
            return WROTE if r else NEVER_TOLD.format(sha[:12])
    plain = [x for x in brought if x not in joins]
    sha, whose = await authorship.leads_work(db, repo, base, plain, me)
    if whose == "git":
        return "git does not say what came in"
    if whose == "nobody":
        return NEVER_TOLD.format(sha[:12])
    return f"{WROTE} ({sha[:12]} is their change)" if sha else ""


async def _went_in(db: Database, task_id: str, sha: str, me: str) -> tuple[str, str]:
    """(the card's commit that `sha` brought to main, why it cannot be reviewed by shipping it). git decides, in the repositories the hub
    knows."""
    repo, tip, checked = await approval.newest(db, task_id)
    if not checked:
        return "", "its branch is in a repository the hub does not watch"
    for where in [repo] if repo else await truth.repos(db):
        if await truth.git(where, "merge-base", "--is-ancestor", sha, truth.trunk(where)) is None:
            continue
        if tip and await truth.git(where, "merge-base", "--is-ancestor", tip, sha) is None:
            return "", f"the card's newest commit {tip[:12]} is not in what was shipped"
        judged = tip or sha
        merge = await _merge_of(where, judged)
        came = await truth.git(where, "rev-list", judged, f"^{merge}^1") if merge else None
        if not came:
            return "", f"git does not say what came in with {judged[:12]}: no merge brought it"
        brought = came.split()
        if not tip and not await _names(where, task_id, merge, brought):
            return "", f"nothing that came in with {sha[:12]} names this card"
        return judged, await _not_others(db, where, f"{merge}^1", brought, me)
    return "", f"the hub does not see {sha[:12]} on the main branch"


async def shipped(
    db: Database, state: Any, ctx: AuthContext, task_id: str, sha: str
) -> dict[str, Any]:
    """The ship tool merged `sha` for this card and its check passed. When the caller is the team's lead, that is the lead's review of
    the card's commit in it: an APPROVE, recorded as "reviewed by shipping", so that the deploy completes the card. Who the caller is
    comes from the token, what went in from git. It never stands in for a review of one's own work and never takes CHANGES back; when it
    does not count, the card says so and what is missing. `line`: the same words for the tool's output."""
    from hub.teams import pipeline

    on()
    sha = (sha or "").strip().lower()
    if not FULL.fullmatch(sha):
        raise HubError(422, "sha: the full id of the commit that was merged")
    r, team = await pipeline._load(db, ctx, task_id)  # noqa: SLF001
    cm.need_tasks(ctx)
    await get_limits(state).guard_paused(db, ctx)
    is_lead = await cm.is_lead(db, ctx, team)
    judged, lacking = await _went_in(db, task_id, sha, ctx.agent_id)
    stands = await approval.stands(db, task_id)
    me, ts, posted = ctx.agent_id, now(), None
    out: dict[str, Any] = {"message_id": task_id, "recorded": False, "sha": judged}
    async with db.write() as c:
        # the card as it is now: a verdict, a block or another ship may have come while git was asked
        async with c.execute(
            "SELECT t.state, t.assignee_id, EXISTS (SELECT 1 FROM task_blockers b WHERE b.task_id=t.message_id AND b.resolved_at IS NULL)"
            " AS waits FROM tasks t WHERE t.message_id=?",
            (task_id,),
        ) as cur:
            card = await cur.fetchone()
        assert card is not None  # it was just read, and a card is never deleted
        async with c.execute(_WROTE, {"card": task_id, "lead": me}) as cur:
            made = await cur.fetchone()
        wrote = made is not None and bool(made["wrote"])
        asked = await named(db, task_id)
        # the lead speaks as the reviewer they are, else in the place of the card's reviewer; never for the second one, asked for beside
        mine = next((x for x in asked if x["reviewer_id"] == me), asked[0] if asked else None)
        others = [x for x in asked if x is not mine]
        waited = [x["reviewer_id"] for x in others if x["verdict"] is None]
        still = f"; still waited for: the verdict of {waited[0]}" if waited else ""
        again = mine is not None and judged and await db.fetchone(
            "SELECT 1 FROM both_card_reviews WHERE task_id=? AND seat=? AND sha=? AND verdict='APPROVE'",
            (task_id, mine["seat"], judged),
        )  # fmt: skip
        against = next((x["verdict_by"] for x in asked if x["verdict"] == "CHANGES"), None)
        if card["state"] in FINISHED:
            return {**out, "line": f"the card is already {card['state']}: nothing to record"}
        if mine is not None and mine["verdict"] == "APPROVE" and (stands or again) and not against:
            return {**out, "line": f"the card has the APPROVE of {mine['verdict_by']} already{still}"}  # fmt: skip
        if not is_lead:
            lacking = f"{me} is not the team's lead"
        elif card["assignee_id"] == me:
            lacking = "the lead is the card's own assignee"
        elif wrote:
            lacking = WROTE
        elif against:
            lacking = f"{against} asked for changes, and that stands until it is handed in again"
        elif card["waits"]:
            lacking = "the card is blocked"
        elif card["state"] == "submitted":
            lacking = "the card is in the backlog, with nothing handed in"
        if lacking and mine is None:
            return {**out, "line": "nobody was asked to review this card: nothing to record"}
        if lacking:
            needs = [x["reviewer_id"] for x in asked if x["verdict"] != "APPROVE"] or [asked[0]["reviewer_id"]]  # fmt: skip
            line = f"shipped {sha[:12]}, which is no review of this card: {lacking}. It still needs the verdict of {' and '.join(needs)}"
            await late.keep_in(c, me, task_id, card["state"], line, late=False)
            return {**out, "line": line}
        said = f"{BY_SHIPPING}: the team's lead {me} merged {judged[:12]} with the ship tool"
        out |= {"recorded": True, "line": said + still}
        if mine is None:
            # nothing waits for a review: a note, and no verdict that later work would have to renew
            await late.keep_in(c, me, task_id, card["state"], said, late=False)
            return out
        if card["state"] != "review":
            # as `verdict` does; before the row is written, because a new hand-in clears it
            said += " (moved to review by this)"
            await audit(c, me, "task.stage", task_id, {"from": card["state"], "to": "review", "note": said})  # fmt: skip
        await _put(c, task_id, "review", ts, others)
        await _write(c, task_id, mine["seat"], ["", judged], mine["reviewer_id"], "APPROVE", me, ts)
        await audit(c, me, "task.review.verdict", task_id, {"verdict": "APPROVE", "sha": judged, "shipped": sha})  # fmt: skip
        posted = await dtasks._record_update(
            c, task_id, me, "review", f"APPROVE: {said}{still}", None
        )  # noqa: SLF001
    await dtasks._announce(db, state.notifier, me, posted)  # noqa: SLF001
    # what is live already (a branch that is live itself) has no deploy to wait for
    await derive.run(db, state, task_id)
    return out
