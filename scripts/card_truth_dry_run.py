#!/usr/bin/env python3
"""CARD-TRUTH B dry run: what the new rules would do on a COPY of the hub database (never the live file; nothing is written).

python scripts/card_truth_dry_run.py /path/to/copy-of-hub.db
"""

from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hub.db.conn import Database
from hub.teams import cardtruth, forgotten


async def main(path: str, ahead: float = 0.0) -> int:
    db = await Database.open(path)
    at = datetime.now(UTC) + timedelta(days=ahead)
    print(f"CARD-TRUTH B dry run on {path} at {at:%F %T}Z")
    held = await cardtruth.held_teams(db, at)
    print(
        f"\n5. held (team stopped over {cardtruth.HELD_AFTER_S // 86400} days): {len(held)} team(s)"
    )
    for h in held:
        print(f"   {h['id']}: {h['cards']} open cards, stopped {h['days']} d")
    print("   line for Ayman:", await cardtruth.line(db, at) or "(none)")
    j = await cardtruth.junk(db, at)
    print(
        f"\n6. junk (no title, no team, open over {cardtruth.JUNK_S // 86400} days): {len(j)} would be archived: {[x['id'] for x in j]}"
    )
    f = await forgotten.scan(db, at)
    print(
        f"\n7a. forgotten cards in progress (assignee idle, untouched over {forgotten.FORGOTTEN_S // 3600} h): {len(f)}"
    )
    for r in f:
        print(
            f"   {r['id']} assignee {r['assignee_id']} (lead {r['lead']}){' LEAD-OWNED' if r['assignee_id'] == r['lead'] else ''}"
        )
    rv = await forgotten.scan_reviews(db, at)
    print(f"7b. cards in review with no verdict for over {forgotten.REVIEW_S // 3600} h: {len(rv)}")
    for r in rv:
        print(f"   {r['id']} author {r['assignee_id']} reviewer {r['reviewer'] or '(none named)'}")
    refused = await db.fetchall(
        "SELECT r.task_id, t.state, r.reviewer_id FROM card_reviews r JOIN tasks t ON t.message_id=r.task_id"
        " WHERE r.sha='' AND r.verdict IS NULL AND t.state NOT IN ('review','completed','canceled','failed')"
    )
    print(
        f"4. review requested but the card is not in review (their verdicts were refused): {len(refused)}"
    )
    for r in refused:
        print(
            f"   {r['task_id']} is {r['state']}, reviewer {r['reviewer_id']}: a verdict is now recorded and moves it"
        )
    await db.conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1], float(sys.argv[2]) if len(sys.argv) > 2 else 0.0)))
