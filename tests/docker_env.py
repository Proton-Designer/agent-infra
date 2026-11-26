"""W2-13: where the Docker daemon is, for the tests that need a real one (testcontainers).

testcontainers reads DOCKER_HOST and otherwise assumes /var/run/docker.sock. colima and recent Docker Desktop put their socket
under the home folder instead, so the live tests errored on machines that had a daemon all along. Only a missing DOCKER_HOST is
filled in; what a developer or CI set is never changed."""

from __future__ import annotations

import os
from collections.abc import Callable, MutableMapping
from pathlib import Path

SYSTEM_SOCKET = Path("/var/run/docker.sock")
HOME_SOCKETS = (".colima/default/docker.sock", ".docker/run/docker.sock")  # colima, Docker Desktop


def configure(
    env: MutableMapping[str, str] = os.environ,
    home: Path | None = None,
    is_socket: Callable[[Path], bool] = Path.is_socket,
) -> None:
    if env.get("DOCKER_HOST"):
        return
    home = home or Path.home()
    colima, desktop = (home / s for s in HOME_SOCKETS)
    # colima first: where it is installed it is the daemon in use. Desktop only when the usual socket is not there
    found = colima if is_socket(colima) else None
    if found is None and not is_socket(SYSTEM_SOCKET) and is_socket(desktop):
        found = desktop
    if found is None:
        return
    env["DOCKER_HOST"] = f"unix://{found}"
    # inside the daemon's VM the socket is at the usual path: that is what a helper container has to mount
    env.setdefault("TESTCONTAINERS_DOCKER_SOCKET_OVERRIDE", str(SYSTEM_SOCKET))


def unreachable_reason() -> str | None:
    """None when a daemon answers; otherwise why not, for pytest.skip."""
    try:
        import docker
    except ImportError:
        return "the docker package (testcontainers[neo4j]) is not installed"
    try:
        client = docker.from_env(timeout=5)
        try:
            client.ping()
        finally:
            client.close()
    except Exception as e:  # noqa: BLE001  no socket, daemon stopped, no permission: all mean "not here"
        return f"no Docker daemon answers ({type(e).__name__})"
    return None
