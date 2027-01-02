"""WHAT COMES BACK IN REVIEW OPENS A CARD (item 17). A reviewer who sends a card back names the kind of mistake (`kind: <word>`,
kept in the audit row). On Mondays from 06:00: a kind seen on two or more cards in 14 days gets one card for the lead, with the
cards, the commits that were sent back and the command that closes it (`scripts/lesson_check.py`).

Same switches and places as what repeats (hub.machines.incidents): HUB_LESSON_CARDS=on makes a card, else only "would open: ..."
on the System page; a card that was closed and comes back gets a new one that names it; at most 3 a week. `other` never opens
one. Every word on a card is one of this file's, an id or a commit: never a reviewer's text."""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from hub import clockguard
from hub.console import timefmt
from hub.db.conn import Database
from hub.machines import incidents

PREFIX = "lesson:"  # the key of its rows in incident_cards
# the words a reviewer names (hub/teams/reviews.py: KINDS) and what a card's title says for each
KINDS = {
    "check-was-red": "handed in with a red check",
    "alarm-repeats": "an alarm that repeats",
    "request-hidden": "a request to the owner is hidden",
    "says-done": "says done and it is not",
    "no-limit": "a query or wait without a limit",
    "right-too-wide": "a right that is too wide",
    "test-proves-nothing": "a test that proves nothing",
    "other": "",  # never a card
}
SPAN = timedelta(days=14)
CARDS, A_WEEK, HOUR = 2, 3, 6


def wanted(sent_back: Iterable[tuple[str, str, str, datetime]], after: dict[str, datetime], now: datetime) -> list[incidents.Want]:  # fmt: skip
    """`sent_back`: (kind, card, commit, when), any order. `after`: per key, when its last card was closed; only what was sent
    back since counts. The kinds with the most cards first."""
    by_kind: dict[str, dict[str, str]] = {}
    for kind, card, sha, at in sorted(sent_back, key=lambda x: x[3]):
        since = max(now - SPAN, after.get(PREFIX + kind, now - SPAN))
        if KINDS.get(kind) and since < at <= now:
            by_kind.setdefault(kind, {})[card] = sha  # a card's newest send-back
    out = []
    for kind, cards in sorted(by_kind.items(), key=lambda x: (-len(x[1]), x[0])):
        if len(cards) < CARDS:
            continue
        listed = "\n".join(
            f"- {card}, sent back at {sha[:12] or 'a commit nobody named'}"
            for card, sha in list(cards.items())[-8:]
        )
        sha = next(
            (s[:12] for s in reversed(cards.values()) if s), "<the commit that was sent back>"
        )
        body = (
            f"Reviews sent {len(cards)} cards back for this in 14 days:\n{listed}\n\n"
            "done_when: lesson_check ends with 0, for a test marked guard that refuses the mistake:\n"
            f"`uv run python scripts/lesson_check.py --test <the test> --bad {sha} --good <the mended commit>`\n\n"
            "A lesson no test can express is closed by the lead with a reason (docs/runbooks/lessons.md)."
        )
        out.append(incidents.Want(PREFIX + kind, f"Comes back in review: {KINDS[kind]}"[:60], body))
    return out


async def _sent_back(
    db: Database, teams: list[str], now: datetime
) -> list[tuple[str, str, str, datetime]]:
    rows = await db.fetchall(
        "SELECT l.target, l.detail, l.at FROM audit_log l JOIN tasks t ON t.message_id=l.target"
        " WHERE l.action='task.review.verdict' AND l.at >= ? AND t.team_id IN (SELECT value FROM json_each(?))",
        ((now - SPAN).strftime("%Y-%m-%dT%H:%M:%S"), json.dumps(teams)),
    )
    out = []
    for r in rows:
        try:
            d = json.loads(r["detail"])
        except (ValueError, TypeError):
            continue
        at = incidents._at(r["at"])  # noqa: SLF001
        if (
            at
            and isinstance(d, dict)
            and d.get("verdict") == "CHANGES"
            and isinstance(d.get("kind"), str)
        ):
            out.append((d["kind"], r["target"], str(d.get("sha") or ""), at))
    return out


async def _made(db: Database, title: str) -> str | None:
    """An open card of this lesson that is on the board already: one whose making was not remembered (a write that failed, a
    restart in between) is taken over, never made a second time."""
    r = await db.fetchone(
        "SELECT message_id FROM tasks WHERE team_id=? AND title=? AND state NOT IN ('completed','canceled','failed')"
        " ORDER BY message_id LIMIT 1",
        (incidents.TEAM, title),
    )
    return r["message_id"] if r else None


def _week(at: datetime) -> str:
    return "{}-{:02d}".format(*at.astimezone(ZoneInfo(timefmt.zone_name())).isocalendar()[:2])


async def look(db: Database, state: Any, at: datetime | None = None) -> None:
    """Once a week: the first pass on or after Monday 06:00."""
    at = at or datetime.now(UTC)
    local = at.astimezone(ZoneInfo(timefmt.zone_name()))
    if (local.weekday() == 0 and local.hour < HOUR) or await clockguard.holds():
        return
    week = _week(at)
    done = await db.fetchone("SELECT value FROM hub_state WHERE key='lessons:week'")
    if done and done["value"] == week:
        return
    live = state.settings.lesson_cards == "on"
    stamp = at.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    rows = {k: r for k, r in (await incidents._rows(db)).items() if k.startswith(PREFIX)}  # noqa: SLF001
    open_, after = set(), {}
    for key, row in rows.items():
        if row["closed_at"] is not None:
            if closed := incidents._at(row["closed_at"]):  # noqa: SLF001
                after[key] = closed
        elif row["task_id"] is not None:
            if await incidents._closed(db, row["task_id"]):  # noqa: SLF001
                await incidents._close(db, key, stamp)  # noqa: SLF001
                task = await db.fetchone("SELECT updated_at FROM tasks WHERE message_id=?", (row["task_id"],))  # fmt: skip
                # closed in the middle of the week: what came back since then counts
                after[key] = (incidents._at(task["updated_at"]) if task else None) or at  # noqa: SLF001
            else:
                open_.add(key)
    teams = [t.strip() for t in state.settings.lesson_teams.split(",") if t.strip()]
    want = wanted(await _sent_back(db, teams, at), after, at)
    for key, row in rows.items():  # a "would open" whose reason is gone leaves the page
        if row["closed_at"] is None and row["task_id"] is None and key not in {w.key for w in want}:
            await incidents._close(db, key, stamp)  # noqa: SLF001
    made_all = True
    if live:
        for w in [w for w in want if w.key not in open_]:
            if task_id := await _made(db, w.title):
                await incidents._keep(db, w, task_id, stamp)  # noqa: SLF001
                open_.add(w.key)
    # a card that could not be made is tried again in the same week: those made before it still count
    now_kept = (await incidents._rows(db)).values()  # noqa: SLF001  with the ones just taken over
    used = sum(
        1 for r in now_kept
        if str(r["key"]).startswith(PREFIX) and r["task_id"] and (o := incidents._at(r["opened_at"])) and _week(o) == week  # noqa: SLF001
    )  # fmt: skip
    for w in [w for w in want if w.key not in open_][: max(0, A_WEEK - used)]:
        before = rows[w.key]["task_id"] if w.key in rows else None
        if not live:
            await incidents._keep(db, w, None, stamp)  # noqa: SLF001
            incidents.log.info("would open: %s", w.title)
        elif task_id := await incidents._open(db, state, w, before, at):  # noqa: SLF001
            await incidents._keep(db, w, task_id, stamp)  # noqa: SLF001
        else:
            made_all = False  # tried again at a later pass
    if made_all:
        async with db.write() as c:
            await c.execute(
                "INSERT INTO hub_state(key, value, updated_at) VALUES ('lessons:week', ?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (week, stamp),
            )
