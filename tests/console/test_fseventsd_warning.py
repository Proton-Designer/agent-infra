"""The macOS file-event service that leaks memory is named among the system items, with the fix, once per episode."""

from datetime import UTC, datetime

import pytest

from hub import machine_memory
from hub.console import home, service

TOP = """Processes: 3 total
PID    COMMAND          MEM
1      launchd          20M+
319    fseventsd        {mem}
400    WindowServer     7G
"""


def test_the_footprint_is_read_from_top_in_any_unit():
    assert machine_memory.parse(TOP.format(mem="5104K")) == 5104 * 1024
    assert machine_memory.parse(TOP.format(mem="20G-")) == 20 * 1024**3
    assert machine_memory.parse(TOP.format(mem="0B")) == 0
    assert machine_memory.parse("PID COMMAND MEM\n") == 0


async def _items(hub):
    bar = await service.status_bar(hub.db, hub.app.state, "ayman")
    return await home.health_items(hub.db, "ayman", bar["system"]["problems"], datetime.now(UTC))


@pytest.mark.asyncio
async def test_over_the_limit_it_is_a_system_item_with_the_fix_and_small_again_it_is_gone(
    hub, monkeypatch
):
    for size, said in ((2 * 1024**3, False), (20 * 1024**3, True), (6 * 1024**2, False)):
        monkeypatch.setattr(machine_memory, "_read", lambda size=size: size)
        await machine_memory.check(hub.app.state)
        texts = [i["text"] for i in await _items(hub) if i["key"] == "health:fseventsd"]
        assert texts == ([machine_memory.SAID] if said else [])
    assert "sudo -n /usr/bin/killall fseventsd" in machine_memory.SAID
