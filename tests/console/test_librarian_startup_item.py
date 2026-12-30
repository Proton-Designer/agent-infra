"""AGENT-HOMES: a librarian stopped at a startup question is named among the system items while it is."""

from datetime import UTC, datetime

import pytest

from hub.console import home, service


@pytest.mark.asyncio
async def test_the_item_is_there_while_the_note_is_and_gone_with_it(hub, tmp_path):
    hub.app.state.settings.librarian_dir = str(tmp_path)
    note = tmp_path / ".startup-question"
    for stopped in (False, True, False):
        note.write_text("Claude in Chrome\n") if stopped else note.unlink(missing_ok=True)
        bar = await service.status_bar(hub.db, hub.app.state, "ayman")
        items = await home.health_items(
            hub.db, "ayman", bar["system"]["problems"], datetime.now(UTC)
        )
        texts = [i["text"] for i in items if i["key"] == "health:librarian-start"]
        assert texts == ([home.HEALTH_WORDS["librarian-start"][0]] if stopped else [])
