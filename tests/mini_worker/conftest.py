"""TASK-186 archived #work-queue on every new hub. The retired mini-worker's tests still exercise its round trip through that room, so
here (and only here) the seed leaves it open."""

import pytest

from hub.db import migrate


@pytest.fixture(autouse=True)
def open_work_queue(monkeypatch):
    monkeypatch.setattr(migrate, "ARCHIVED_SEED", frozenset())
