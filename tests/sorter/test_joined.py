"""The sorter with the real domains, sources and queue (not the stand-ins of conftest.py): made-up Google, made-up session."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from hub.domains import service as domains
from hub.sorter import service
from hub.sorter.ports import NoProjects, Ports
from hub.sources import queue
from hub.sources import service as sources_service
from tests.collectors.conftest import MARK, STRANGER, mail
from tests.sorter.conftest import FakeSorter, Faults, answer
from tests.sources.conftest import FOLDER, HIM, TZ, Town, connected, db, town

__all__ = ["connected", "db", "town"]  # fixtures
MIN = timedelta(minutes=1)


async def test_a_mail_goes_from_gmail_to_a_result_and_away_again(connected: Town):
    async with connected.db.write() as c:
        await domains.seed(c, connected.now)
        [first, *_] = await domains.tree(c)
    said: list[Any] = []

    def say(batch: Any) -> list[dict[str, Any]]:
        said.append(batch)
        return [
            answer(c.key, domain_id=first.id, summary="Asks for a deck")
            for c in batch.conversations
        ]

    sorting = service.Sorting(
        connected.db,
        Ports(domains, NoProjects(), connected.sources, queue),
        connected.collectors.sender,
        service.Config(mode="on", accounts=(FOLDER,), tz=TZ),
        make_sorter=lambda _account: FakeSorter(Faults(), say=say),
        memory_high=_no,
    )
    assert (
        await sorting.mode() == "shadow"
    )  # nowhere to land yet: a trial, whatever the switch says
    connected.google.deliver(mail(f"The deck {MARK}", STRANGER, body=f"by Friday {MARK}"))
    await connected.turn()
    connected.now += 10 * MIN
    await sorting.turn(connected.now)
    [batch] = said
    assert MARK in batch.conversations[0].messages[0].text and first.id in [
        d.id for d in batch.domains
    ]
    [r] = await connected.db.fetchall("SELECT * FROM sort_results")
    assert (r["source_id"], r["domain_id"], r["landed"]) == ("gmail-personal", first.id, 0)
    assert [q["state"] for q in await connected.queue("gmail-personal")] == ["done"]
    assert MARK not in (await connected.dump()).lower()
    # "Delete what was stored" takes the results too
    sources_service.on_forget(service.forget_source)
    await connected.disconnect("gmail-personal")
    await sources_service.forget(connected.db, HIM, "gmail-personal")
    assert await connected.db.fetchall("SELECT * FROM sort_results") == []


async def _no() -> bool:
    return False
