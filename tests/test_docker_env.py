"""W2-13: the live tests find colima's or Docker Desktop's socket by themselves, never override what is set, and skip (with the
reason) rather than error when no daemon answers."""

from __future__ import annotations

from pathlib import Path

from tests.docker_env import SYSTEM_SOCKET, configure, unreachable_reason

HOME = Path("/home/u")
COLIMA, DESKTOP = HOME / ".colima/default/docker.sock", HOME / ".docker/run/docker.sock"


def run(env: dict[str, str], *sockets: Path) -> dict[str, str]:
    configure(env, HOME, lambda p: p in sockets)
    return env


def test_colima_is_found_and_the_helper_containers_get_the_inside_path():
    assert run({}, COLIMA, SYSTEM_SOCKET) == {
        "DOCKER_HOST": f"unix://{COLIMA}",
        "TESTCONTAINERS_DOCKER_SOCKET_OVERRIDE": "/var/run/docker.sock",
    }


def test_docker_desktop_only_when_the_usual_socket_is_not_there():
    assert run({}, DESKTOP)["DOCKER_HOST"] == f"unix://{DESKTOP}"
    assert run({}, DESKTOP, SYSTEM_SOCKET) == {}


def test_nothing_is_changed_when_docker_host_is_set_or_there_is_no_socket():
    assert run({"DOCKER_HOST": "tcp://x:1"}, COLIMA) == {"DOCKER_HOST": "tcp://x:1"}
    assert run({}) == {}
    assert (
        run({"TESTCONTAINERS_DOCKER_SOCKET_OVERRIDE": "/mine"}, COLIMA)[
            "TESTCONTAINERS_DOCKER_SOCKET_OVERRIDE"
        ]
        == "/mine"
    )


def test_no_daemon_gives_a_reason_not_an_error(monkeypatch):
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent/docker.sock")
    reason = unreachable_reason()
    assert reason and "no Docker daemon" in reason
