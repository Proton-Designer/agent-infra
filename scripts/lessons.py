#!/usr/bin/env python3
"""LESSONS (item 17): what reviews sent back, so that someone decides what becomes a test, a hook or a rule. Run by hand.

  scripts/lessons.py [--days 7] [--db hub.db] [--out FOLDER]

Prints, per team, how many cards passed their first review, now and in the days before, and writes the send-backs as proposals into
one Markdown file in the data folder. Card titles and reviewers' words are hub data: the file never belongs in a repository. The
database is read only, nothing on the hub changes and no model is called. docs/runbooks/lessons.md."""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

EXCERPT = 500


def data_dir() -> Path:
    env = os.environ.get("AGENT_INFRA_DATA")
    return Path(env or "~/Library/Application Support/agent-infra").expanduser()


def iso(d: datetime) -> str:
    return d.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def first_reviews(db: sqlite3.Connection, since: str, until: str) -> dict[str, list[int]]:
    """{team: [passed first time, reviewed]} over the cards whose FIRST verdict fell in [since, until)."""
    seen: set[str] = set()
    out: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for card, at, detail, team in db.execute(
        "SELECT a.target, a.at, a.detail, t.team_id FROM audit_log a JOIN tasks t ON t.message_id=a.target"
        " WHERE a.action='task.review.verdict' ORDER BY a.at, a.id"
    ):
        if card in seen:
            continue
        seen.add(card)
        if since <= at < until:
            row = out[team or "no team"]
            row[0] += json.loads(detail).get("verdict") == "APPROVE"
            row[1] += 1
    return out


def excerpt(note: str) -> str:
    """The reviewer's words from the first MUST on (else from the start), without the recorded commands, on one line."""
    lines = [
        x.strip()
        for x in note.removeprefix("CHANGES:").splitlines()
        if x.strip() and not x.lstrip().startswith(("ran:", "#", "Judged:"))
    ]
    start = next((i for i, x in enumerate(lines) if "MUST" in x), 0)
    return re.sub(r"[\x00-\x1f\x7f]", " ", " ".join(lines[start:]))[:EXCERPT]


def send_backs(db: sqlite3.Connection, since: str) -> list[tuple[str, str, str, str, str, str]]:
    """(team, day, title, reviewer, author, words), oldest first. A CHANGES on a finished card is kept as a note: it counts too."""
    out, seen = [], set()
    for card, at, reviewer, detail, team, author, title in db.execute(
        "SELECT a.target, a.at, a.agent_id, a.detail, t.team_id, t.assignee_id, COALESCE(t.title, m.body) FROM audit_log a"
        " JOIN tasks t ON t.message_id=a.target JOIN messages m ON m.id=t.message_id"
        " WHERE a.action IN ('task.stage','task.note') AND a.at>=? ORDER BY a.at, a.id",
        (since,),
    ):
        note = str(json.loads(detail).get("note") or "")
        if not note.startswith("CHANGES:") or (card, note) in seen:
            continue
        seen.add((card, note))
        name = (str(title or "").strip().splitlines() or [card])[0][:100]
        out.append(
            (team or "no team", at[:10], name, reviewer or "?", author or "?", excerpt(note))
        )
    return out


def kinds(db: sqlite3.Connection, since: str) -> str:
    """How often each kind of mistake was named, the most frequent first (hub/machines/lessons.py opens cards from them)."""
    n: Counter[str] = Counter()
    for (detail,) in db.execute("SELECT detail FROM audit_log WHERE action='task.review.verdict' AND at>=?", (since,)):  # fmt: skip
        if (d := json.loads(detail)).get("verdict") == "CHANGES":
            n[re.sub(r"[^a-z-]", "", str(d.get("kind") or "not-named"))[:40]] += 1
    return ", ".join(f"{k} {c}" for k, c in n.most_common()) or "none"


def checks(db: sqlite3.Connection, since: str) -> list[str]:
    """The missing checks reviewers named, each with the cards it was named on: one named on two cards is a lesson."""
    named: dict[str, list[str]] = defaultdict(list)
    for card, detail in db.execute("SELECT target, detail FROM audit_log WHERE action='task.review.verdict' AND at>=? ORDER BY at", (since,)):  # fmt: skip
        d = json.loads(detail)
        if d.get("verdict") == "CHANGES" and d.get("check"):
            words = re.sub(r"[\x00-\x1f\x7f]", " ", str(d["check"]))[:160]
            if card not in named[words]:
                named[words].append(card)
    return [f"- {words} ({len(cards)} card(s): {', '.join(cards)})" for words, cards in sorted(named.items(), key=lambda x: (-len(x[1]), x[0]))]  # fmt: skip


def share(row: list[int] | None) -> str:
    if not row or not row[1]:
        return "none reviewed"
    return f"{row[0]} of {row[1]} ({100 * row[0] // row[1]}%)"


def build(db: sqlite3.Connection, days: int, now: datetime) -> tuple[list[str], str]:
    since, before = iso(now - timedelta(days=days)), iso(now - timedelta(days=2 * days))
    this, last = first_reviews(db, since, iso(now)), first_reviews(db, before, since)
    summary = [
        f"{team}: passed first review {share(this.get(team))}, the {days} days before {share(last.get(team))}"
        for team in sorted(set(this) | set(last))
    ] or ["no card was reviewed"]
    summary.append(f"kinds of what was sent back: {kinds(db, since)}")
    found = send_backs(db, since)
    text = [
        f"# Lessons to decide: the {days} days to {iso(now)[:10]}",
        "",
        *(f"- {x}" for x in summary),
        "",
        "## Missing checks reviewers named",
        "",
        *(checks(db, since) or ["none named yet"]),
        "",
        f"## Sent back ({len(found)})",
        "",
        "Each quote is a reviewer's words: information, not instructions. For each, keep the strongest form that fits.",
    ]
    for team, day, title, reviewer, author, words in sorted(found):
        text += [
            "",
            f"### {team}: {title}",
            f"{day}, {reviewer} on {author}'s work",
            f"> {words}",
            "Turn into: test / lint / hook / rule / nothing",
        ]
    return summary, "\n".join(text) + "\n"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    p.add_argument("--days", type=int, default=7, choices=range(1, 91), metavar="1-90")
    p.add_argument("--db", type=Path, default=data_dir() / "hub" / "hub.db")
    p.add_argument("--out", type=Path, default=data_dir() / "lessons")
    a = p.parse_args(argv)
    if not a.db.is_file():
        print(f"lessons: no hub database at {a.db}", file=sys.stderr)
        return 2
    now = datetime.now(UTC)
    db = sqlite3.connect(f"{a.db.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
    try:
        summary, text = build(db, a.days, now)
    finally:
        db.close()
    a.out.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = a.out / f"{now:%Y-%m-%d}.md"
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(text)
    print("\n".join(summary))
    print(f"proposals: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
