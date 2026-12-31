"""A blocked card is looked at again (item 19a): every other check leaves blocked cards out as "somebody else's turn", so nobody ever asked
that somebody. This does:

  blocked on an agent or a team   after AGENT_S that agent (or that team's lead) is asked; after LEAD_S the card's own lead
  blocked on Ayman                after LEAD_S the card's LEAD: is it still needed? Never Ayman himself: he has it on Home

then again every AGAIN_S while nothing changes. The time runs from when the card was blocked or last touched, so a note on it ("still
true, because ...") counts as a look. All that one agent is to be asked about comes in ONE message a day at most: ids, hours and names only.

Left alone: a paused hub or team; an agent that itself rightly waits (hub.teams.waits); a wait that ends by itself on a date, with an
open question to Ayman, or with a card that is being worked on (that card has its own checks).

HUB_BLOCKED_CLOCK = off | shadow | on (hub_state `blocked_clock_mode` overrides without a restart). `shadow`, the default, sends nothing
and counts whom it would have asked: one audit row each (`blocked_clock.counted`) and one line in the digest."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from hub.db.audit import audit
from hub.db.conn import Database
from hub.delivery import reminders
from hub.limits import Limits
from hub.messages import system_posts
from hub.teams import ask_owner, blockers, waits

MODES = ("off", "shadow", "on")
MODE = "shadow"  # set from the settings when the hub starts
MODE_KEY = "blocked_clock_mode"
KEY = "blocked-clock:"
AGENT_S = 24 * 3600
LEAD_S = 3 * 86400
AGAIN_S = 7 * 86400
DAY_S = 24 * 3600
LISTED = 10
COUNTED = "blocked_clock.counted"


@dataclass(frozen=True)
class Turn:
    row: str  # the blocker
    card: str
    holder: str | None
    on: str
    since: str  # when it was blocked or last touched
    as_lead: bool


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _s(a: str, b: str) -> float:
    """Seconds from a to b."""
    t = [datetime.fromisoformat(x.replace("Z", "+00:00")) for x in (a, b)]
    return (t[1] - t[0]).total_seconds()


async def mode(db: Database) -> str:
    row = await db.fetchone("SELECT value FROM hub_state WHERE key=?", (MODE_KEY,))
    if row and row["value"] in MODES:
        return row["value"]
    # NIGHT-4: with the blocker pass on, the clock really asks (design step 5); its own switch still wins
    on = await db.fetchone("SELECT 1 FROM hub_state WHERE key='blocker_pass_mode' AND value='on'")
    return "on" if on and MODE != "off" else MODE


async def turns(db: Database, at: datetime) -> dict[str, list[Turn]]:
    """Whose turn has lasted too long: agent -> the cards, oldest first. Reads only."""
    stamp = _iso(at)
    rows = await db.fetchall(
        "SELECT b.id, b.task_id, b.on_kind, b.on_id, MAX(b.created_at, t.updated_at) AS since, t.assignee_id, m.lead_agent_id AS lead,"
        " CASE WHEN b.on_kind='team' THEN (SELECT x.lead_agent_id FROM teams x WHERE x.id=b.on_id) ELSE b.on_id END AS asked,"
        " b.until_kind, (SELECT u.state FROM tasks u WHERE u.message_id=b.until_id) AS until_state"
        " FROM task_blockers b JOIN tasks t ON t.message_id=b.task_id JOIN teams m ON m.id=t.team_id"
        " WHERE b.resolved_at IS NULL AND t.state IN ('input_required','review') AND m.status='running'"
        " AND COALESCE(b.until_kind,'')!='date' AND NOT "
        + ask_owner.PENDING_SQL
        + " ORDER BY since"
    )
    queue, out = waits.jobs() if rows else {}, {}
    for r in rows:
        if r["until_kind"] == "card" and r["until_state"] != "submitted":
            continue
        age, asked = _s(r["since"], stamp), r["asked"]
        on = "Ayman" if r["on_kind"] == "owner" else r["on_id"]
        turn = (r["id"], r["task_id"], r["assignee_id"], on, r["since"])
        if (
            age >= AGENT_S
            and r["on_kind"] != "owner"
            and r["until_kind"] != "card"
            and asked != r["lead"]
            and await blockers.alive(db, asked)
            and await waits.judge(db, asked, at, queue) is not None
        ):
            out.setdefault(asked, []).append(Turn(*turn, as_lead=False))
        own = (
            asked == r["lead"] and r["on_kind"] != "owner"
        )  # it is the lead's own turn: a day, as for anybody
        if age >= (AGENT_S if own else LEAD_S) and await blockers.alive(db, r["lead"]):
            out.setdefault(r["lead"], []).append(Turn(*turn, as_lead=not own))
    return out


def _text(turns: list[Turn], at: str) -> str:
    def line(t: Turn) -> str:
        h = int(_s(t.since, at) // 3600)
        ago = f"{h // 24} d" if h >= 48 else f"{h} h"
        held = f"{t.holder} waits" if t.holder else "nobody holds it"
        return f"{t.card} ({held}{f' on {t.on}' if t.as_lead else ''}, {ago})"

    mine = [line(t) for t in turns if not t.as_lead]
    team = [line(t) for t in turns if t.as_lead]
    out = []
    if mine:
        out.append(
            f"Cards blocked on you: {', '.join(mine)}. For each: do what it waits for and call unblock_task, or tell its holder when."
        )
    if team:
        out.append(
            f"Blocked cards of your team that nobody has touched: {', '.join(team)}. For each: is it still needed? Ask again, do without "
            "(unblock_task), park it, or cancel it. If it rightly waits, say so on it (move_task, stage blocked, with a note)."
        )
    return "\n".join(out)


async def sweep(db: Database, state: Any, at: datetime | None = None) -> dict[str, list[str]]:
    """One pass. The agents asked (or, in shadow, counted) now, with the cards named."""
    how = await mode(db)
    if how == "off" or await Limits.is_paused(db):
        return {}
    at = at or datetime.now(UTC)
    stamp, done = _iso(at), {}
    for who, all_turns in (await turns(db, at)).items():
        key = f"{KEY}{how}:{who}"
        kept_sql = ("SELECT value FROM hub_state WHERE key=?", (key,))
        kept = await db.fetchone(*kept_sql)
        was = json.loads(kept["value"]) if kept else {"at": "", "told": {}}
        if was["at"] and _s(was["at"], stamp) < DAY_S:
            continue
        told = {t.row: was["told"][t.row] for t in all_turns if t.row in was["told"]}
        # a card is due when its time has passed since it was last touched, and AGAIN_S since it was last asked about
        due = [t for t in all_turns if t.row not in told or _s(max(told[t.row], t.since), stamp) >= AGAIN_S]  # fmt: skip
        if not due:
            continue
        now, more = due[:LISTED], len(due) - LISTED
        text = _text(now, stamp) + (f"\nAnd {more} more, tomorrow." if more > 0 else "")
        cards = [t.card for t in now]
        room, seq = "", None
        data = {"kind": "blocked_cards", "cards": cards}
        async with db.write() as c:
            if await db.fetchone(*kept_sql) != kept:
                continue  # asked by another pass since this one looked
            if not await reminders.stands(c, who, data):
                continue  # none of them waits any more since they were read
            if how == "on":
                room, seq = await system_posts.insert_agent(c, who, text, data)
            else:
                await audit(c, "system", COUNTED, who, {"cards": cards})
            value = json.dumps({"at": stamp, "told": told | {t.row: stamp for t in now}})
            await c.execute(
                "INSERT INTO hub_state(key, value, updated_at) VALUES (?,?,?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (key, value, stamp),
            )
        notifier = getattr(state, "notifier", None)
        if notifier is not None and seq is not None:
            await notifier.publish(room, seq, [who])
        done[who] = cards
    return done


async def digest_line(db: Database, since: str) -> str:
    """Counting only: what it would have done since."""
    if await mode(db) != "shadow":
        return ""
    rows = await db.fetchall(
        "SELECT target, detail FROM audit_log WHERE at >= ? AND action=?", (since, COUNTED)
    )
    if not rows:
        return ""
    cards = {x for r in rows for x in json.loads(r["detail"]).get("cards", [])}
    return f"blocked clock (counting only, nobody was asked): {len({r['target'] for r in rows})} agents about {len(cards)} cards"
