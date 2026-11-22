"""TEMPORARY stand-in for hub.auth.deps until eng1's TASK-003 lands (contract-auth.md).
Importing this module installs the stub only if hub.auth.deps is missing. Delete once merged."""

from __future__ import annotations

import importlib.util
import sys
import types
from dataclasses import dataclass


def _install() -> None:
    try:
        if importlib.util.find_spec("hub.auth.deps") is not None:
            return
    except ModuleNotFoundError:
        pass
    mod = types.ModuleType("hub.auth.deps")

    @dataclass(frozen=True)
    class AuthContext:
        agent_id: str
        kind: str
        tier: str
        scopes: frozenset[str]
        parent_id: str | None = None

    async def current_agent(request=None):  # overridden in tests
        raise RuntimeError("override current_agent")

    mod.AuthContext = AuthContext  # type: ignore[attr-defined]
    mod.current_agent = current_agent  # type: ignore[attr-defined]
    sys.modules["hub.auth.deps"] = mod


_install()
