"""The drill's heartbeat speaks of a Brain only where the row runs one."""

from __future__ import annotations

from typing import Any

import pytest

from scripts.breakit import copy, rows_tell


class Drill:
    tokens = {"heartbeat": "t"}
    repo = copy.REPO

    def __init__(self, brain: bool) -> None:
        self.brain, self.env_ = brain, {}

    def loaded(self, name: str) -> bool:
        return self.brain and name == "brain-mcp"

    def env(self, **more: str) -> dict[str, str]:
        return more

    def stop_job(self, name: str) -> None:
        pass

    def start_job(self, name: str, command: list[str], env: dict[str, str], **kw: Any) -> None:
        self.env_ = env


@pytest.mark.parametrize("brain", [True, False])
def test_a_row_without_a_brain_asks_the_stand_in(brain: bool) -> None:
    c = Drill(brain)
    rows_tell._heartbeat(c)  # type: ignore[arg-type]  # noqa: SLF001
    port = copy.BRAIN_PORT if brain else copy.ALARM_PORT
    assert c.env_["HUB_HEARTBEAT_BRAIN_URL"].startswith(f"http://127.0.0.1:{port}/")
