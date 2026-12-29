"""What must be true after the fix. All of these FAIL on 788d60bd."""

from __future__ import annotations

from datetime import timedelta

from hub.delivery import librarian as lib
from tests.auth.conftest import Hub
from tests.delivery.conftest import hub  # noqa: F401
from tests.delivery.test_repro_G_librarian_path import T0, _indexer, _librarian, _to_librarian
from tests.items.conftest import FakePush, World, local
from tests.items.conftest import db as items_db  # noqa: F401
from tests.teams.conftest import make_team


async def test_changed_notes_reach_the_librarian_through_the_indexers_real_path(hub: Hub, tmp_path):
    await _librarian(hub)
    events, _ = await _indexer(hub, tmp_path)
    await events.batch_summary(30, 20, 0)
    assert await lib.check_librarian(hub.db, None, clock=lambda: T0 + timedelta(days=30)) is not None
    await events.close()


async def test_a_team_nobody_wrote_about_leaves_a_note_request(hub: Hub):
    await _librarian(hub)
    await make_team(hub)
    assert await _to_librarian(hub) != []


async def test_a_dead_mini_rings_with_no_collector_on(items_db):
    now = local(10)
    w = World(items_db, FakePush(now), now, mode="off")
    await w.run(local(11))
    w.mini = False
    await w.run(local(20))
    assert w.push.phone != []
