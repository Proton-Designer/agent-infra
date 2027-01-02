"""Test isolation: nothing a developer has in the shell or in a local `.env` may change a test.

Every HUB_*, BRAIN_* and NEO4J_* variable is removed for the duration of each test (NEO4J_TEST_*
stay: they are how the live Neo4j tests are pointed at a disposable database), and the settings
classes stop reading `.env`. A test that wants a value sets it explicitly (`monkeypatch.setenv`
or a constructor argument).
"""

from __future__ import annotations

import importlib
import os
import socket
from pathlib import Path

import pytest
from pydantic_settings import BaseSettings

from tests import docker_env
from tests.no_live.sitecustomize import closed
from tests.platform_rules import (  # noqa: F401  what a run may leave out, and that it says so
    ordinary_permissions,
    pytest_collection_modifyitems,
    pytest_sessionfinish,
    pytest_terminal_summary,
    pytest_testnodedown,
)
from tests.template_db import migrated_once  # noqa: F401  the migrations run once a process, then a copy

docker_env.configure()  # W2-13: before any test imports testcontainers

_SETTINGS_MODULES = ("hub.config", "brain.config", "brain.mcp.config")
_PREFIXES = ("HUB_", "BRAIN_", "NEO4J_")
_KEEP_PREFIX = "NEO4J_TEST_"


def _settings_classes() -> list[type[BaseSettings]]:
    for name in _SETTINGS_MODULES:
        try:
            importlib.import_module(name)
        except ImportError:  # e.g. brain.mcp on a branch that does not have it yet
            continue
    found: list[type[BaseSettings]] = []
    stack = list(BaseSettings.__subclasses__())
    while stack:
        cls = stack.pop()
        found.append(cls)
        stack.extend(cls.__subclasses__())
    return [c for c in found if c.__module__.startswith(("hub", "brain"))]


@pytest.fixture(autouse=True)
def no_live_service(monkeypatch: pytest.MonkeyPatch) -> None:
    """In this process a live service on this machine answers no test: the connection is refused, as where nothing runs."""
    refuse, refuse_ex = closed(socket.socket.connect, socket.socket.connect_ex)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse_ex)


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # no test may see the developer's real LaunchAgents (the console's service rows look for hub-node, mini-worker, ...)
    monkeypatch.setenv("AGENT_INFRA_AGENTS", str(tmp_path / "no-LaunchAgents"))
    # a test that reloads a job with a fake launchctl writes its off-note here, never into the live data folder
    monkeypatch.setenv("AGENT_INFRA_OFF_DIR", str(tmp_path / "off-notes"))
    # nor which Claude account this machine's services were moved to
    monkeypatch.setenv("CLAUDE_ACCOUNTS_FILE", str(tmp_path / "no-claude-accounts"))
    # nor the real agent-job queue of this machine: a job that waits there would show up in a test's reports
    monkeypatch.setenv("AGENT_JOBS_DIR", str(tmp_path / "no-agent-jobs"))
    # ...and this machine's disk holds no job a test starts (the tests of that hold set their own floor)
    monkeypatch.setenv("AGENT_JOBS_MIN_FREE_GB", "0")
    for key in list(os.environ):
        if key.startswith(_PREFIXES) and not key.startswith(_KEEP_PREFIX):
            monkeypatch.delenv(key)
    for cls in _settings_classes():
        monkeypatch.setitem(cls.model_config, "env_file", None)
    # never pick up a developer's real Google service account key from the default path
    # never the real one: on the Mini that is what he ticked
    monkeypatch.setenv("HUB_MESSAGES_WISH", str(tmp_path / "messages-wish"))
    monkeypatch.setenv("BRAIN_GOOGLE_SA_KEY_FILE", "/nonexistent/google-service-account.json")
