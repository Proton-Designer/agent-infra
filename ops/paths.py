"""Where things live in production. Everything under one data dir, owned by the user, 0700."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

LABEL_PREFIX = "com.agent-infra"
SERVICES = ("hub", "brain-mcp", "brain-indexer")
ALL_UNITS = (*SERVICES, "backup")


@dataclass(frozen=True)
class Layout:
    home: Path
    data: Path  # ~/Library/Application Support/agent-infra
    logs: Path  # ~/Library/Logs/agent-infra
    agents: Path  # ~/Library/LaunchAgents

    @property
    def hub_db(self) -> Path:
        return self.data / "hub" / "hub.db"

    @property
    def indexer_db(self) -> Path:
        return self.data / "indexer" / "indexer.db"

    @property
    def backups(self) -> Path:
        return self.data / "backups" / "hub"

    @property
    def secrets(self) -> Path:
        return self.data / "secrets"

    @property
    def prod_env(self) -> Path:
        return self.data / "prod.env"

    def dirs(self) -> list[Path]:
        return [self.data, self.hub_db.parent, self.indexer_db.parent, self.backups, self.secrets]


def layout(env: dict[str, str] | None = None) -> Layout:
    e = os.environ if env is None else env
    home = Path(e.get("HOME") or Path.home()).resolve()
    data = Path(
        e.get("AGENT_INFRA_DATA") or home / "Library" / "Application Support" / "agent-infra"
    )
    return Layout(
        home=home,
        data=data,
        logs=Path(e.get("AGENT_INFRA_LOGS") or home / "Library" / "Logs" / "agent-infra"),
        agents=Path(e.get("AGENT_INFRA_AGENTS") or home / "Library" / "LaunchAgents"),
    )
