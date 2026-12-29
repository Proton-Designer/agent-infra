"""What the 8:00 and 18:00 digest says: what needs him, at most three questions, what was saved about him since the last one, and
which agents are down. Text only: nothing is sent here, and nothing to say means None.

One change of a fact is one line with a short id, so a wrong one is undone with one word. A question he does not answer waits
14 days (`ASK_AGAIN`) before it is put again; the fact it is about stays "unconfirmed since" in the meantime.

A question's kept statement (fact_questions.statement, JSON) is read by these keys, all optional: subject (the name as it was
said), attribute, value, near (names that look alike), said_by, valid_from, valid_to. It may hold an outsider's words, so this text is for Ayman only."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any

from hub.db.conn import Database
from hub.facts.card import clean, day, iso, last_day, parse

MAX_LINES = 15
MAX_QUESTIONS = 3
ASK_AGAIN = timedelta(days=14)
SLOTS = (8, 18)  # local hours
LATE = timedelta(hours=2)  # a hub that was off at the slot still sends it this long after


@dataclass(frozen=True)
class Digest:
    text: str
    question_ids: tuple[str, ...]  # only what the text really shows
    change_ids: tuple[str, ...]


def short(row_id: str) -> str:
    """The end of a ULID: its random part, short enough to type back."""
    return row_id[-6:]


def _json(text: str | None) -> dict[str, Any]:
    try:
        data = json.loads(text or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _what(subject_id: str | None, name: str, attribute: str) -> str:
    """What a line is about: Blue Kite (its status), your home, Harbor Cafe's rent."""
    if attribute == "status" and subject_id != "ayman":
        return clean(name)
    whose = "your" if subject_id == "ayman" else f"{clean(name)}'s"
    return f"{whose} {clean(attribute).replace('_', ' ')}"


def _who(row: dict[str, Any], tz: tzinfo) -> str:
    on = (
        day(parse(row["said_at"]), tz).rsplit(" ", 1)[0] if row.get("said_at") else "an unknown day"
    )
    by = clean(str(row.get("said_by") or "an agent"))
    if row.get("source") == "owner":
        return f"you said so on {on}"
    if row.get("source") == "relay":
        return f"{by} says you said so on {on}"
    return f"from {by}, {on}"


def _change(row: Any, tz: tzinfo) -> str:
    after, before = _json(row["after"]), _json(row["before"])
    what = _what(row["subject_id"], row["name"], row["attribute"])
    if after:
        said = f"Saved: {what} is {clean(str(after.get('value', '')))} ({_who(after, tz)})."
    else:
        said = f"No longer current: {what} is {clean(str(before.get('value', '')))}."
        if before.get("valid_to") and before["valid_to"] <= row["at"]:
            return said  # it ended on its own date: there is nothing to undo
    return f"{said} Undo: {short(row['id'])}"


def _dates(st: dict[str, Any], tz: tzinfo) -> str:
    """The dates a yes would save with it."""
    start, end = st.get("valid_from"), st.get("valid_to")
    return (f" from {day(parse(start), tz)}" if start else "") + (f" until {last_day(parse(end), tz)}" if end else "")  # fmt: skip


def _question(row: Any, tz: tzinfo) -> str:
    """One plain sentence that a yes, a no or a name (for an end: a date) answers."""
    st = _json(row["statement"])
    name = clean(str(row["name"] or st.get("subject") or "this"))
    attribute = str(row["attribute"] or st.get("attribute") or "status")
    value = clean(str(st.get("value") or row["value"] or "")) + _dates(st, tz)
    what = _what(row["subject_id"], name, attribute)
    by = clean(str(st.get("said_by") or "An agent"))
    near = st.get("near")
    if row["why"] == "check":
        ask = f"Is {what} still {clean(str(row['value']))}?"
    elif row["why"] == "name":
        said = clean(str(st.get("subject") or name))
        like = [clean(str(n)) for n in near[:3]] if isinstance(near, list) else []
        ask = f'Who or what is "{said}"' + (
            f": {', '.join(like)} or something new?" if like else "?"
        )
    elif row["why"] == "clash":
        ask = f"Is {what} now {value}" + (
            f", not {clean(str(row['holds']))}?" if row["holds"] else "?"
        )
    elif row["why"] == "end_date":
        ask = f"Until which day is {what} {value}?"
    elif row["why"] == "speaker":
        ask = f"{by} says you said that {what} is {value}. Did you?"
    else:  # sensitive
        ask = f"Is it right that {what} is {value}?"
    return f"Question {short(row['id'])}: {ask}"


async def _questions(db: Database, now: datetime) -> list[Any]:
    # "asked" counts per topic, closed ones too: a question that comes back under a new id is still the same question.
    # A check question whose fact was confirmed or ended meanwhile is no longer one.
    return await db.fetchall(
        "SELECT q.*, s.name, f.attribute, f.value,"
        # what a clash is with: the fact that is current when he is asked, not when it came up
        " (SELECT h.value FROM facts h WHERE h.state='current' AND h.subject_id=q.subject_id"
        "  AND h.attribute=CASE WHEN json_valid(q.statement) THEN q.statement->>'$.attribute' END"
        "  AND (h.valid_to IS NULL OR h.valid_to > :now)) AS holds"
        " FROM fact_questions q"
        " LEFT JOIN facts f ON f.id=q.fact_id"
        " LEFT JOIN fact_subjects s ON s.id=COALESCE(q.subject_id, f.subject_id)"
        " WHERE q.closed_at IS NULL"
        " AND NOT EXISTS (SELECT 1 FROM fact_questions p WHERE p.topic=q.topic AND p.asked_at > :cut)"
        " AND (f.asked_at IS NULL OR f.asked_at <= :cut)"
        " AND (q.why != 'check' OR (f.state='current' AND f.check_by <= :now"
        "      AND (f.valid_to IS NULL OR f.valid_to > :now)))"
        # who waited longest since it came up or was last put: with many due, none starves behind the oldest three
        " ORDER BY COALESCE(q.asked_at, q.created_at), q.id LIMIT :n",
        {"cut": iso(now - ASK_AGAIN), "now": iso(now), "n": MAX_QUESTIONS},
    )


async def build(
    db: Database, now: datetime, tz: tzinfo, items: Sequence[str] = (), down: Sequence[str] = ()
) -> Digest | None:
    """`items`: lines the board says need him. `down`: agents that do not answer."""
    questions = await _questions(db, now)
    changes = await db.fetchall(
        "SELECT ch.*, s.name FROM fact_changes ch JOIN fact_subjects s ON s.id=ch.subject_id"
        " WHERE ch.shown_at IS NULL AND ch.undone_at IS NULL ORDER BY ch.at, ch.id"
    )
    lines = [("", clean(x)) for x in items]
    lines += [(q["id"], _question(q, tz)) for q in questions]
    lines += [(ch["id"], _change(ch, tz)) for ch in changes]
    lines += [("", f"Not answering: {clean(x)}") for x in down]
    if not lines:
        return None
    shown = lines if len(lines) <= MAX_LINES else lines[: MAX_LINES - 1]
    text = [line for _, line in shown]
    if len(shown) < len(lines):
        text.append(f"... and {len(lines) - len(shown)} more")
    ids = {i for i, _ in shown}
    return Digest(
        "\n".join(text),
        tuple(q["id"] for q in questions if q["id"] in ids),
        tuple(ch["id"] for ch in changes if ch["id"] in ids),
    )


async def mark_shown(db: Database, digest: Digest, now: datetime) -> None:
    """After it was sent: its questions rest for 14 days, its changes are not told again."""
    at = iso(now)
    async with db.write() as c:
        for q in digest.question_ids:
            await c.execute("UPDATE fact_questions SET asked_at=? WHERE id=?", (at, q))
            await c.execute(
                "UPDATE facts SET asked_at=? WHERE id=(SELECT fact_id FROM fact_questions WHERE id=?)",
                (at, q),
            )
        for ch in digest.change_ids:
            await c.execute(
                "UPDATE fact_changes SET shown_at=? WHERE id=? AND shown_at IS NULL", (at, ch)
            )


def due(last_sent: datetime | None, now: datetime, tz: tzinfo) -> datetime | None:
    """The slot to send now (its time in UTC), or None. `last_sent`: when the last one went out, or its slot. A slot is a wall
    clock time, so it stays at 8:00 on the days the clocks change."""
    local = now.astimezone(tz)
    for hour in SLOTS:
        slot = local.replace(hour=hour, minute=0, second=0, microsecond=0, fold=0).astimezone(UTC)
        if slot <= now <= slot + LATE and (last_sent is None or last_sent < slot):
            return slot
    return None
