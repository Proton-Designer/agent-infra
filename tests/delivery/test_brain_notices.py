# ruff: noqa: F811
"""TASK-239: only the indexer's identity may send a Brain notice; the words are the hub's; Ayman alone reads it; once a week."""

from __future__ import annotations

from hub.messages import system_posts
from tests.hubtest import as_, hub

BODY = {"kind": "dead_links", "value": 7.5, "ids": ["abc_1-2"]}


async def test_a_brain_notice_is_for_ayman_once_a_week_and_only_from_the_indexer(tmp_path):
    from hub.config import Settings
    from hub.delivery.brain_notices import router

    async with hub(tmp_path) as (c, db):
        app = c._transport.app  # type: ignore[attr-defined]
        app.include_router(router)
        # the harness has no brain-indexer agent: let carol be the configured indexer identity
        app.state.settings = Settings(_env_file=None, librarian_updates_sender="carol")  # type: ignore[call-arg]
        assert Settings(_env_file=None).librarian_updates_sender == "brain-indexer"  # type: ignore[call-arg]
        for who in ("alice", "ayman", "pub"):
            assert (
                await c.post("/v1/brain/notices", json=BODY, headers=as_(who))
            ).status_code == 403
        bad = {**BODY, "ids": ["has space and words"]}
        assert (
            await c.post("/v1/brain/notices", json=bad, headers=as_("carol"))
        ).status_code == 422
        assert (
            await c.post("/v1/brain/notices", json={**BODY, "kind": "x"}, headers=as_("carol"))
        ).status_code == 422
        first = await c.post("/v1/brain/notices", json=BODY, headers=as_("carol"))
        assert first.json() == {"posted": True, "already_told": False}, first.text
        again = await c.post("/v1/brain/notices", json=BODY, headers=as_("carol"))
        assert again.json() == {"posted": False, "already_told": True}
        # a week the caller invents changes nothing: the window is the hub's
        other = await c.post(
            "/v1/brain/notices", json={**BODY, "week": "1999-W01"}, headers=as_("carol")
        )
        assert other.json() == {"posted": False, "already_told": True}
        rows = await db.fetchall("SELECT room_id, body FROM messages")
        assert [(r["room_id"], r["body"]) for r in rows] == [
            (system_posts.OWNER_ROOM, "Brain: dead links are at 7.5% (line: 5%). Ids: abc_1-2")
        ]


async def test_a_slept_night_has_its_own_key_and_leaves_a_real_failure_to_be_told(tmp_path):
    from hub.config import Settings
    from hub.delivery.brain_notices import router

    async with hub(tmp_path) as (c, db):
        app = c._transport.app  # type: ignore[attr-defined]
        app.include_router(router)
        app.state.settings = Settings(_env_file=None, librarian_updates_sender="carol")  # type: ignore[call-arg]
        for kind in ("nightly_slept", "nightly_failed"):
            r = await c.post(
                "/v1/brain/notices", json={"kind": kind, "value": 1}, headers=as_("carol")
            )
            assert r.json() == {"posted": True, "already_told": False}, (kind, r.text)
