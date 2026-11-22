import json

from hub.db.util import new_id, now
from tests.auth.conftest import Hub, hub  # noqa: F401  (re-export fixture)


async def add_message(
    h: Hub,
    sender: str,
    *,
    room: str = "room-general",
    body: str = "hi",
    kind: str = "text",
    mentions: list[str] | None = None,
    expires_at: str | None = None,
    publish_to: list[str] | None = None,
    task: bool = False,
) -> tuple[str, int]:
    """Insert a message via SQL (as eng2's send path would), then notify after commit."""
    mid = new_id()
    async with h.db.write() as c:
        cur = await c.execute(
            "INSERT INTO messages(id, room_id, sender_id, kind, body, mentions, created_at,"
            " expires_at) VALUES (?,?,?,?,?,?,?,?)",
            (mid, room, sender, kind, body, json.dumps(mentions or []), now(), expires_at),
        )
        seq = cur.lastrowid
        if task:
            await c.execute("INSERT INTO tasks(message_id, updated_at) VALUES (?,?)", (mid, now()))
    assert seq is not None
    if publish_to is not None:
        await h.client._transport.app.state.notifier.publish(room, seq, publish_to)  # type: ignore[attr-defined]
    return mid, seq
