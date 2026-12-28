from __future__ import annotations

import pytest

from tests.facts.world import world


@pytest.fixture
async def w(tmp_path):
    async with world(tmp_path) as made:
        yield made
