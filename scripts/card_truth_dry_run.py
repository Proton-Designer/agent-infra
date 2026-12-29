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
from hub.db.migrate import migrate
from hub.teams import cardtruth, derive, forgotten


async def main(path: str, ahead: float = 0.0) -> int:
    db = await Database.open(path)
    await migrate(
        db
    )  # the COPY gets the new migrations (064: teams.status_at), never the live file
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
        "SELECT r.task_id, t.state, r.reviewer_id FROM both_card_reviews r JOIN tasks t ON t.message_id=r.task_id"
        " WHERE r.sha='' AND r.verdict IS NULL AND t.state NOT IN ('review','completed','canceled','failed')"
    )
    print(
        f"4. review requested but the card is not in review (their verdicts were refused): {len(refused)}"
    )
    for r in refused:
        print(
            f"   {r['task_id']} is {r['state']}, reviewer {r['reviewer_id']}: a verdict is now recorded and moves it"
        )
    print("\n--- CARD-TRUTH C ---")
    derive.ON = True
    from pathlib import Path

    from hub.teams import approval, truth

    truth.DEPLOY_DIR = Path.home() / "Library/Application Support/agent-infra/deploy"
    watched = await derive._watched(db, False)  # noqa: SLF001
    c1 = []
    for card in await derive._cards(db, ("review",)):  # noqa: SLF001
        mv = await derive.derive(db, card, watched)
        if mv.to == "completed" and not mv.held:
            c1.append((card.id, mv.why))
    print(f"C1/C7. cards in review that git/approval now completes: {len(c1)}")
    for cid, why in c1:
        print(f"   {cid}: {why}")
    print(
        f"C2. teamless orphans archived (open, untouched {cardtruth.JUNK_S // 86400} d): {[(x['id'], x['why']) for x in j]}"
    )
    sa = await forgotten.scan_stale_active(db, at)
    print(
        f"C4. cards in progress untouched over {forgotten.STALE_ACTIVE_S // 3600} h while the owner is busy (one DM per lead): {len(sa)}"
    )
    for r in sa:
        print(f"   {r['id']} assignee {r['assignee_id']} lead {r['lead']}")
    bl = await forgotten.scan_backlog(db, at)
    for team, cards in bl.items():
        old = [c for c in cards if c["days"] >= 7]
        print(
            f"C3. backlog list for {cards[0]['lead']} ({team}): {len(cards)} card(s), {len(old)} over 7 d"
        )
    held = await cardtruth.held_teams(db, at)
    print(f"C6. held teams (clock = status_at): {[(h['id'], h['days'], h['cards']) for h in held]}")
    rows = await db.fetchall(
        "SELECT id, status, status_at, updated_at FROM teams WHERE status IN ('stopped','archived') ORDER BY status_at"
    )
    for r in rows[:6]:
        print(
            f"   {r['id']} {r['status']} status_at {r['status_at']} (updated_at {r['updated_at']})"
        )
    del approval
    await db.conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1], float(sys.argv[2]) if len(sys.argv) > 2 else 0.0)))
