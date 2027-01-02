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
# the words `hub-card verdict` offers (hub_teams/assets/hub_card.py: KINDS) and what a card's title says for each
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
        listed = "\n".join(f"- {card}, sent back at {sha[:12]}" for card, sha in list(cards.items())[-8:])
        sha = list(cards.values())[-1][:12]
        body = (
            f"Reviews sent {len(cards)} cards back for this in 14 days:\n{listed}\n\n"
            "Done when a test marked guard refuses the mistake and was seen to:\n"
            f"`uv run python scripts/lesson_check.py --test <the test> --bad {sha} --good <the mended commit>`\n\n"
            "A lesson no test can express is closed by the lead with a reason (docs/runbooks/lessons.md)."
        )
        out.append(incidents.Want(PREFIX + kind, f"Comes back in review: {KINDS[kind]}"[:60], body))
    return out


async def _sent_back(db: Database, now: datetime) -> list[tuple[str, str, str, datetime]]:
    rows = await db.fetchall(
        "SELECT target, detail, at FROM audit_log WHERE action='task.review.verdict' AND at >= ?",
        ((now - SPAN).strftime("%Y-%m-%dT%H:%M:%S"),),
    )
    out = []
    for r in rows:
        try:
            d = json.loads(r["detail"])
        except (ValueError, TypeError):
            continue
        at = incidents._at(r["at"])  # noqa: SLF001
        if at and isinstance(d, dict) and d.get("verdict") == "CHANGES" and isinstance(d.get("kind"), str):
            out.append((d["kind"], r["target"], str(d.get("sha") or ""), at))
    return out


async def look(db: Database, state: Any, at: datetime | None = None) -> None:
    """Once a week: the first pass on or after Monday 06:00."""
    at = at or datetime.now(UTC)
    local = at.astimezone(ZoneInfo(timefmt.zone_name()))
    if (local.weekday() == 0 and local.hour < HOUR) or await clockguard.holds():
        return
    week = "{}-{:02d}".format(*local.isocalendar()[:2])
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
                after[key] = at
            else:
                open_.add(key)
    want = wanted(await _sent_back(db, at), after, at)
    for key, row in rows.items():  # a "would open" whose reason is gone leaves the page
        if row["closed_at"] is None and row["task_id"] is None and key not in {w.key for w in want}:
            await incidents._close(db, key, stamp)  # noqa: SLF001
    made_all = True
    for w in [w for w in want if w.key not in open_][:A_WEEK]:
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
