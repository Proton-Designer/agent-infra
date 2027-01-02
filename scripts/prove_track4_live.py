#!/usr/bin/env python3
"""THE LIVE PROOF OF TRACK 4: one real card, the real librarian, a real later card. For the prover, once the code is live.

This only READS (hub.db and brain-usage.db, both opened read only). The switches are changed by whoever deploys (lead), for
this one run, and taken back afterwards.

ON, before the card is finished:
  1. hub settings: HUB_BRAIN_DECISIONS=agent-hub (restart the hub as a release does). BRAIN_USAGE_LOG=1 for brain-mcp.
  2. the later agent: holds brain:read today only `lead` (others wait for Ayman's yes). Its session has the Brain server
     (brain-for-members) and is started with BRAIN_CARD_NOTES=1 in its environment; the agent-hub plugin is 0.2.27 or later.
THE RUN:
  3. a real card of team agent-hub is finished, its handoff holding a real decision. Note its card id.
  4. the librarian's next pass (or ask it): new_decisions, one dated line into the project's note, decisions_done.
     -> `prove_track4_live.py --hub-db <hub.db> --card <id>` prints PASS 1 and the note's Drive id. Open the note: the line
        must be there and say who decided, never as Ayman's word.
  5. lead gives the later agent a related card and says nothing about notes. The agent moves it to in_progress.
     -> `... --card <id> --usage-db <brain-usage.db> --agent lead` prints PASS 2 (the Brain was asked for the card) and
        PASS 3 (the agent opened that very note by itself). PASS 3 is the one nothing on stand-ins can show.
OFF, after the run: HUB_BRAIN_DECISIONS back to empty and restart; start the agent again without BRAIN_CARD_NOTES."""

from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime
from pathlib import Path


def read_only(path: str) -> sqlite3.Connection:
    return sqlite3.connect(f"{Path(path).expanduser().resolve().as_uri()}?mode=ro", uri=True)


def check(
    hub_db: str, card: str, usage_db: str = "", agent: str = "lead"
) -> list[tuple[str, bool, str]]:
    """(name, passed, what was seen) for each step that can be read."""
    hub = read_only(hub_db)
    try:
        row = hub.execute(
            "SELECT state, note_id, at FROM brain_decisions WHERE task_id=?", (card,)
        ).fetchone()
    finally:
        hub.close()
    if row is None:
        return [("1 the librarian judged the card", False, "no outcome for this card yet")]
    state, note, at = row
    written = state in ("added", "updated") and bool(note)
    out = [
        ("1 the librarian wrote the decision into a note", written, f"{state}, note {note}, {at}")
    ]
    if not (written and usage_db):
        return out
    since = datetime.fromisoformat(at.replace("Z", "+00:00")).timestamp()
    usage = read_only(usage_db)
    try:
        asked = usage.execute(
            "SELECT COUNT(*) FROM calls WHERE agent=? AND tool='find_notes' AND at>?",
            (agent, since),
        ).fetchone()[0]
        opened = usage.execute(
            "SELECT tool, at FROM reads WHERE agent=? AND drive_id=? AND at>? ORDER BY at LIMIT 1",
            (agent, note, since),
        ).fetchone()
    finally:
        usage.close()
    out.append(
        ("2 the Brain was asked when a card started", asked > 0, f"{asked} time(s) by {agent}")
    )
    out.append(
        (
            "3 the agent opened that note by itself",
            opened is not None,
            f"{opened[0]}" if opened else "not opened",
        )
    )
    return out


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="read the live evidence of track 4")
    p.add_argument("--hub-db", required=True)
    p.add_argument("--card", required=True)
    p.add_argument("--usage-db", default="")
    p.add_argument("--agent", default="lead")
    a = p.parse_args(argv)
    got = check(a.hub_db, a.card, a.usage_db, a.agent)
    for name, passed, seen in got:
        print(f"{'PASS' if passed else 'NOT YET'} {name}: {seen}")
    return 0 if all(passed for _, passed, _ in got) else 1


if __name__ == "__main__":
    sys.exit(main())
