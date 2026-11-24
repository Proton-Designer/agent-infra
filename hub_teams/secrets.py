"""Where member tokens live on the host: macOS Keychain item `agent-hub-team`, account = agent id (docs/80 §4.2). Never a file in the
repo or the team dir, never printed. `FakeStore` is for tests (an in-memory dict)."""

from __future__ import annotations

import subprocess
from typing import Protocol

ITEM = "agent-hub-team"


class SecretStore(Protocol):
    def get(self, agent_id: str) -> str | None: ...
    def set(self, agent_id: str, token: str) -> None: ...
    def delete(self, agent_id: str) -> None: ...


class KeychainStore:
    def __init__(self, item: str = ITEM, binary: str = "security"):
        self.item, self.bin = item, binary

    def get(self, agent_id: str) -> str | None:
        r = subprocess.run(
            [self.bin, "find-generic-password", "-s", self.item, "-a", agent_id, "-w"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        return r.stdout.strip() or None if r.returncode == 0 else None

    def set(self, agent_id: str, token: str) -> None:
        # -U updates in place. The token is passed as an argument (visible to `ps` for the instant the command runs): this is the
        # same exposure as every other `security add-generic-password` use on this machine; there is no stdin form.
        r = subprocess.run(
            [self.bin, "add-generic-password", "-U", "-s", self.item, "-a", agent_id, "-w", token],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if r.returncode != 0:
            raise RuntimeError(f"keychain write failed for {agent_id} (exit {r.returncode})")

    def delete(self, agent_id: str) -> None:
        """Remove the item; an item that is not there is fine (idempotent teardown)."""
        r = subprocess.run(
            [self.bin, "delete-generic-password", "-s", self.item, "-a", agent_id],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if r.returncode not in (0, 44):  # 44 = errSecItemNotFound
            raise RuntimeError(f"keychain delete failed for {agent_id} (exit {r.returncode})")


class FakeStore:
    def __init__(self) -> None:
        self.d: dict[str, str] = {}

    def get(self, agent_id: str) -> str | None:
        return self.d.get(agent_id)

    def set(self, agent_id: str, token: str) -> None:
        self.d[agent_id] = token

    def delete(self, agent_id: str) -> None:
        self.d.pop(agent_id, None)
