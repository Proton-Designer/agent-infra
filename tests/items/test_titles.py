"""ADR 0008: without `Config.titles` no word from outside is in a push. A marker word stands in every field that comes from
outside, and everything handed to the push service is searched for it."""

from __future__ import annotations

from datetime import timedelta

import pytest

from hub.items import store
from hub.items.plan import Notice
from hub.items.sender import Config
from tests.items.conftest import QUIET_ID, Ev, FakePush, World, flight, local

MARK = "zanzibar"


async def _day(db, titles: bool) -> tuple[World, list[str]]:
    """Every kind of notice there is. Returns every text that left."""
    now = local(10)
    w = World(db, FakePush(now), now, titles=titles)
    await w.watch("calendar", f"calendar:{MARK}", "mail")
    texts: list[str] = []
    real = w.push.send

    async def send(push_id, text, at, critical):
        texts.append(text)
        await real(push_id, text, at, critical)

    w.push.send = send
    w.calendar_ok = False
    w.answers = False

    async def ok():
        async with db.write() as c:
            for name in ("calendar", f"calendar:{MARK}"):
                await store.collector_ok(c, name, w.now)

    async def seen(e: Ev):
        await w.see(e.seen())
        await ok()
        await w.run(w.now + timedelta(minutes=5))

    await ok()
    call = Ev("a", local(15), critical=True, title=f"{MARK} call", place=f"Room {MARK}")
    await seen(call)
    await seen(Ev("b", local(16), title=MARK, alert=False))
    call.start = local(16, 30)  # moved
    await seen(call)
    call.place = f"{MARK} hall"  # New place
    await seen(call)
    for detail in ({"gate": "C40", "status": "on time"}, {"gate": "C42"}, {"gate": MARK}):
        w.mail.append((w.now, _plane(w.now, **detail)))
        await w.run(w.now + timedelta(minutes=2))
    for status in ("delayed", MARK, "cancelled", "confirmed"):
        w.mail.append((w.now, _plane(w.now, status=status)))
        await w.run(w.now + timedelta(minutes=2))
    w.mail.append(
        (
            w.now,
            store.Seen(
                kind="flight",
                aliases=(("gmail", "g1"),),
                seen_at=w.now,
                title=MARK,
                detail={"unparsed": True},
            ),
        )
    )
    await w.run(w.now + timedelta(minutes=2))
    mail = await w.see(
        store.Seen(kind="mail", aliases=(("gmail", "g2"),), seen_at=w.now, title=MARK)
    )
    end = local(9, day=11)
    async with db.write() as c:
        for n, cls, critical in ((1, "now", True), (2, "now", False), (3, "now", False)):
            said = Notice("result", str(n), f"{MARK} {n}", cls, critical, w.now, end)  # type: ignore[arg-type]
            await w.sender.put(c, mail.item_id or "", said, w.now)
    await w.run(local(20))  # the calendars fall silent: alarms; then the digest
    w.mini = False
    await w.run(local(21))  # the quiet push
    w.mini = True
    assert QUIET_ID in {p for _, p, _ in w.push.phone}
    return w, texts


def _plane(at, **detail):
    s = flight(at, start=local(19), title=f"{MARK} air")
    return store.Seen(**{**vars(s), "detail": {"flight": f"{MARK[:3].upper()}1", **detail}})


async def test_off_is_the_default_and_no_outside_word_leaves(db):
    assert Config().titles is False
    w, texts = await _day(db, titles=False)
    everything = "\n".join(texts).lower()
    assert MARK not in everything and "zan1" not in everything
    leads = (
        "3:00 PM event",
        "4:00 PM event",
        "Moved: Wed Feb 10 4:30 PM event",
        "New place: Wed Feb 10 4:30 PM event",
        "Gate C42: Wed Feb 10 7:00 PM flight",
        "New gate: Wed Feb 10 7:00 PM flight",
        "Delayed: Wed Feb 10 7:00 PM flight",
        "New status: Wed Feb 10 7:00 PM flight",
        "Cancelled: Wed Feb 10 7:00 PM flight",
        "Back on: Wed Feb 10 7:00 PM flight",
        "Travel mail, tap to read",
        "News on the hub: mail",
        "No news from calendar for 10 min. Items may be out of date; it may need a new sign-in.",
    )
    assert [x for x in leads if x not in texts] == []
    (digest,) = [x for x in texts if x.startswith(("Digest: ", "Digest:\n"))]
    assert digest.endswith(", on the hub") and "2 mails" in digest  # it is there, and its result
    # the hub's own screen still has the words
    rows = await w.rows("SELECT text FROM item_outbox WHERE class='digest'")
    assert any(MARK in r["text"] for r in rows)


async def test_on_the_titles_are_there(db):
    _, texts = await _day(db, titles=True)
    for x in (
        f"Moved: Wed Feb 10 4:30 PM {MARK} call (Room {MARK})",
        f"{MARK} 1",
        f"No news from calendar:{MARK} for 10 min. Items may be out of date; it may need a new sign-in.",
    ):
        assert x in texts
    assert any(x.startswith("Digest:\n") and f"{MARK} 3" in x for x in texts)


@pytest.mark.parametrize("titles", [True, False])
async def test_a_push_is_never_longer_than_the_service_takes(db, titles):
    """Over 4096 bytes ntfy delivers a file to download instead of the text."""
    now = local(17)
    w = World(db, FakePush(now), now, titles=titles)
    end = now + timedelta(hours=20)
    async with db.write() as c:
        for i in range(12):
            seen = store.Seen(kind="mail", aliases=(("gmail", f"g{i}"),), seen_at=now)
            got = await store.upsert(c, seen, now)
            said = Notice("result", "", "\U0001f6eb" * 300, "digest", False, local(18), end)
            await w.sender.put(c, got.item_id or "", said, now)
    await w.run(local(18, 5))
    ((_, text),) = w.told()
    assert text.startswith(("Digest: ", "Digest:\n")) and len(text.encode()) <= 4096
