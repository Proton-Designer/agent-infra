"""A marker word in a subject, a body, a file's name and text, an event and a sender is in no table, log line, exception or repr,
with every source read, fetched, failing and disconnected."""

from __future__ import annotations

import logging
import traceback
from datetime import timedelta
from typing import Any

from hub.collectors.google import GoogleError
from hub.sources import queue
from hub.sources.base import SourceError
from tests.collectors.conftest import MARK, event, local, mail
from tests.sources.conftest import MIN, Town

EVIL = f"Eve {MARK} <{MARK}@newcomer.example>"
IDS = ("gmail-personal", "gmail-business", "calendar", "drive")


def fill(town: Town) -> None:
    for g in (town.google, town.business):
        g.deliver(mail(f"Hello {MARK}", EVIL, body=f"the {MARK} is here", html=f"<p>{MARK}</p>"))
        g.deliver(mail(f"Your password {MARK}", EVIL, body=MARK))
    town.drive.edit("f", at=town.now, name=f"{MARK}.pdf", lastModifyingUser={"displayName": MARK})
    town.drive.edit("d", at=town.now)
    town.drive.texts["d"] = f"all about {MARK}"
    town.events.append(
        event(
            "e",
            local(15),
            updated=town.now.isoformat(),
            description=MARK,
            organizer={"email": "me@example.test", "self": True, "displayName": MARK},
        )
    )


async def test_the_marker_is_nowhere(connected: Town, caplog, capsys):
    caplog.set_level(logging.DEBUG)
    fill(connected)
    await connected.later()
    async with connected.db.write() as c:
        ptrs = await queue.take(c, connected.now + timedelta(hours=1), MIN, MIN, 100, "b")
    seen: list[str] = [repr(ptrs)]
    for source_id in IDS:
        source = await connected.sources.build(connected.db, source_id)
        got = await source.fetch([p for p in ptrs if p.source_id == source_id])
        assert got and any(MARK in m.title + m.text + m.sender for m in got), source_id
        seen.append(repr(got) + str(got))

    async def bug(*a: Any) -> Any:
        raise ValueError(MARK)

    # a bug and a refusal while reading, in every client
    for g in (connected.google, connected.business, connected.drive):
        g.message = g.file = g.export = bug  # type: ignore[method-assign]
        g.event = bug  # type: ignore[method-assign]
    for source_id in IDS:
        source = await connected.sources.build(connected.db, source_id)
        try:
            seen.append(repr(await source.fetch([p for p in ptrs if p.source_id == source_id])))
        except SourceError as e:
            seen.append("".join(traceback.format_exception(e)))
    connected.google.deliver(mail(f"Again {MARK}", EVIL))
    connected.drive.changed.append({"fileId": "x", "file": {"modifiedTime": MARK, "name": MARK}})
    connected.drive.fail["changes"] = GoogleError("transient", "http_500")
    await connected.later()
    del connected.drive.fail["changes"]
    await connected.later()
    for source_id in IDS:
        await connected.disconnect(source_id)
    out = capsys.readouterr()
    everything = "\n".join([*seen, caplog.text, out.out, out.err, await connected.dump()])
    assert MARK not in everything.lower()
