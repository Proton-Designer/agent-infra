"""Test isolation: nothing a developer has in the shell or in a local `.env` may change a test.

Every HUB_*, BRAIN_* and NEO4J_* variable is removed for the duration of each test (NEO4J_TEST_*
stay: they are how the live Neo4j tests are pointed at a disposable database), and the settings
classes stop reading `.env`. A test that wants a value sets it explicitly (`monkeypatch.setenv`
or a constructor argument).
"""

from __future__ import annotations

import errno
import importlib
import os
import socket
from pathlib import Path

import pytest
from pydantic_settings import BaseSettings

from tests import docker_env
from tests.platform_rules import (  # noqa: F401  what a run may leave out, and that it says so
    ordinary_permissions,
    pytest_collection_modifyitems,
    pytest_sessionfinish,
    pytest_terminal_summary,
    pytest_testnodedown,
)

docker_env.configure()  # W2-13: before any test imports testcontainers

_SETTINGS_MODULES = ("hub.config", "brain.config", "brain.mcp.config")
_PREFIXES = ("HUB_", "BRAIN_", "NEO4J_")
_KEEP_PREFIX = "NEO4J_TEST_"
# Where the services of this project listen on a machine that runs them (hub, brain-mcp, indexer, public endpoint, Neo4j, Ollama). A test
# that reached one would change something real, or pass on one machine and fail on another. tests/test_isolation.py keeps the list whole.
LIVE_PORTS = frozenset({7474, 7687, 8700, 8710, 8711, 8720, 11434})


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


def _to_a_live_service(sock: socket.socket, address: object) -> bool:
    if sock.family not in (socket.AF_INET, socket.AF_INET6) or not isinstance(address, tuple):
        return False
    host, port = str(address[0]), address[1]
    test_db = os.environ.get("NEO4J_TEST_URI", "")  # a disposable one may use the usual port
    return (
        port in LIVE_PORTS
        and (host == "localhost" or host.startswith("127.") or host in ("::1", "0.0.0.0"))
        and not test_db.endswith(f":{port}")
    )


@pytest.fixture(autouse=True)
def no_live_service(monkeypatch: pytest.MonkeyPatch) -> None:
    """In this process a live service on this machine answers no test: the connection is refused, as where nothing runs."""
    connect, connect_ex = socket.socket.connect, socket.socket.connect_ex

    def refuse(sock: socket.socket, address: object) -> None:
        if _to_a_live_service(sock, address):
            raise ConnectionRefusedError(errno.ECONNREFUSED, "a live service: closed to tests")
        connect(sock, address)  # type: ignore[arg-type]

    def refuse_ex(sock: socket.socket, address: object) -> int:
        return errno.ECONNREFUSED if _to_a_live_service(sock, address) else connect_ex(sock, address)  # type: ignore[arg-type]  # fmt: skip

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse_ex)


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # no test may see the developer's real LaunchAgents (the console's service rows look for hub-node, mini-worker, ...)
    monkeypatch.setenv("AGENT_INFRA_AGENTS", str(tmp_path / "no-LaunchAgents"))
    for key in list(os.environ):
        if key.startswith(_PREFIXES) and not key.startswith(_KEEP_PREFIX):
            monkeypatch.delenv(key)
    for cls in _settings_classes():
        monkeypatch.setitem(cls.model_config, "env_file", None)
    # never pick up a developer's real Google service account key from the default path
    monkeypatch.setenv("BRAIN_GOOGLE_SA_KEY_FILE", "/nonexistent/google-service-account.json")
