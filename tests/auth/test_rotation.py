from datetime import UTC, datetime, timedelta

from hub.auth.rotation import ACTION, check_rotation
from hub.auth.tokens import issue_token

from .conftest import Hub

T0 = datetime(2027, 1, 1, tzinfo=UTC)


def iso(d: datetime) -> str:
    return d.isoformat(timespec="milliseconds").replace("+00:00", "Z")


async def age_tokens(hub: Hub, agent: str, days: float) -> None:
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE tokens SET created_at = ? WHERE agent_id = ?",
            (iso(T0 - timedelta(days=days)), agent),
        )


async def ops_texts(hub: Hub) -> list[str]:
    rows = await hub.db.fetchall(
        "SELECT body FROM messages WHERE room_id='dm:ayman:system' AND kind='system'"
        " AND json_extract(data,'$.alert') LIKE 'token-rotation:%'"
    )
    return [r["body"] for r in rows]


async def test_reminds_once_a_week_with_fake_clock(hub: Hub) -> None:
    await hub.make("old-bot")
    await hub.make("fresh-bot")
    await age_tokens(hub, "old-bot", 100)
    await age_tokens(hub, "fresh-bot", 10)
    assert await check_rotation(hub.db, None, 90, lambda: T0) == ["old-bot"]
    assert await check_rotation(hub.db, None, 90, lambda: T0 + timedelta(days=3)) == []
    assert await check_rotation(hub.db, None, 90, lambda: T0 + timedelta(days=8)) == ["old-bot"]
    texts = await ops_texts(hub)
    assert len(texts) == 2 and "old-bot" in texts[0] and "token rotate old-bot" in texts[0]
    assert "fresh-bot" not in " ".join(texts)
    n = await hub.db.fetchone("SELECT COUNT(*) AS n FROM audit_log WHERE action = ?", (ACTION,))
    assert n is not None and n["n"] == 2


async def test_rotation_resets_age_and_expired_tokens_are_ignored(hub: Hub) -> None:
    await hub.make("old-bot")
    await age_tokens(hub, "old-bot", 200)
    async with hub.db.write() as c:  # a rotated (new) token for the same agent
        await issue_token(c, "old-bot", None)
        await c.execute(
            "UPDATE tokens SET created_at = ? WHERE id = (SELECT id FROM tokens WHERE agent_id='old-bot' ORDER BY rowid DESC LIMIT 1)",
            (iso(T0 - timedelta(days=1)),),
        )
    assert await check_rotation(hub.db, None, 90, lambda: T0) == []
    # an old token that already expired cannot authenticate: no reminder
    await hub.make("tmp-bot")
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE tokens SET created_at = ?, expires_at = ? WHERE agent_id='tmp-bot'",
            (iso(T0 - timedelta(days=300)), iso(T0 - timedelta(days=1))),
        )
    assert await check_rotation(hub.db, None, 90, lambda: T0) == []


async def test_disabled_and_revoked(hub: Hub) -> None:
    await hub.make("old-bot")
    await age_tokens(hub, "old-bot", 100)
    assert await check_rotation(hub.db, None, 0, lambda: T0) == []
    async with hub.db.write() as c:
        await c.execute("UPDATE tokens SET revoked_at = ? WHERE agent_id='old-bot'", (iso(T0),))
    assert await check_rotation(hub.db, None, 90, lambda: T0) == []
