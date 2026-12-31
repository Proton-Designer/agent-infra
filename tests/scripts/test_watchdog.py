"""scripts/watchdog.sh: a service that is alive but answers nothing is restarted. launchd only restarts one that exits.

Real curl against throwaway loopback servers on free ports, and a fake launchctl: nothing touches a real service."""

from __future__ import annotations

import os
import plistlib
import socket
import stat
import subprocess
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SERVICES = ("hub", "brain-mcp", "brain-indexer")
ENV = {"hub": "HUB", "brain-mcp": "BRAIN", "brain-indexer": "INDEXER"}
READY = '{"status":"ready","late":[]}'
LOOP_ENDED = '{"status":"not ready","late":[{"part":"doorbells","ended":true}]}'
LOOP_LATE = '{"status":"not ready","late":[{"part":"free disk space (under 2 GB)","ended":false}]}'


class Service:
    """A loopback server that answers as told, or hangs: it takes the connection and never says a word."""

    def __init__(self) -> None:
        self.code, self.body, self.delay_s = 200, READY, 0.0
        self.posts: list[str] = []
        self._hung = socket.socket()
        self._hung.bind(("127.0.0.1", 0))
        self._hung.listen(64)
        service = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                service.posts.append(self.rfile.read(int(self.headers["Content-Length"])).decode())
                self.do_GET()

            def do_GET(self) -> None:  # noqa: N802
                time.sleep(service.delay_s)
                self.send_response(service.code)
                self.send_header("Content-Length", str(len(service.body)))
                self.end_headers()
                self.wfile.write(service.body.encode())

            def log_message(self, format: str, *args: object) -> None:
                pass

        self._live = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._live.serve_forever, daemon=True).start()
        self.hangs = False

    @property
    def url(self) -> str:
        port = self._hung.getsockname()[1] if self.hangs else self._live.server_address[1]
        return f"http://127.0.0.1:{port}/healthz"

    def close(self) -> None:
        self._live.shutdown()
        self._live.server_close()
        self._hung.close()


class Rig:
    def __init__(self, tmp: Path, services: dict[str, Service]) -> None:
        self.tmp, self.data, self.services = tmp, tmp / "data", services
        self.data.mkdir()
        (tmp / "loaded").write_text("".join(f"com.agent-infra.{s}\n" for s in SERVICES))
        self.launchctl = tmp / "launchctl"
        self.launchctl.write_text(f"""#!/bin/bash
label="${{@: -1}}"; label="${{label##*/}}"
if [ "$1" = print ]; then grep -qx "$label" "{tmp}/loaded"; exit; fi
printf '%s %s %s\\n' "$1" "$2" "$label" >>"{tmp}/did"
""")
        self.launchctl.chmod(0o755)
        self.booted = tmp / "booted"
        self.booted.write_text("1")  # booted long ago
        self.sysctl = tmp / "sysctl"
        self.sysctl.write_text(
            f'#!/bin/bash\necho "{{ sec = $(cat "{self.booted}"), usec = 0 }} x"\n'
        )
        self.sysctl.chmod(0o755)
        self.ntfy = Service()

    def run(self, mode: str = "on") -> subprocess.CompletedProcess[str]:
        return self.script(HUB_WATCHDOG=mode)

    def script(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        e = {k: v for k, v in os.environ.items() if not k.startswith(("HUB_", "WATCHDOG_"))}
        e.update(
            LAUNCHCTL=str(self.launchctl),
            AGENT_INFRA_DATA=str(self.data),
            SYSCTL=str(self.sysctl),
            # a hung check costs its whole time limit: short when one is meant to hang, generous when all are meant to answer
            WATCHDOG_TIMEOUT_S="0.3" if any(s.hangs for s in self.services.values()) else "5",
            HUB_HEARTBEAT_NTFY=self.ntfy.url,
            **{f"WATCHDOG_{ENV[n]}_URL": s.url for n, s in self.services.items()},
        )
        e.update(env)
        got = subprocess.run(
            ["/bin/bash", str(ROOT / "scripts" / "watchdog.sh"), *args],
            env=e,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert got.returncode == 0, got.stderr
        return got

    def did(self) -> list[str]:
        p = self.tmp / "did"
        got = p.read_text().splitlines() if p.exists() else []
        p.write_text("")
        return got


def restart(name: str) -> str:
    return f"kill SIGTERM com.agent-infra.{name}"


@pytest.fixture
def rig(tmp_path: Path) -> Iterator[Rig]:
    services = {name: Service() for name in SERVICES}
    rig = Rig(tmp_path, services)
    yield rig
    for s in (*services.values(), rig.ntfy):
        s.close()


@pytest.mark.parametrize("name", SERVICES)
def test_a_hung_service_is_restarted_after_five_silent_checks_and_only_that_one(rig, name):
    rig.services[name].hangs = True
    for n in range(1, 5):
        rig.run()
        assert rig.did() == [], n
    got = rig.run()
    assert rig.did() == [restart(name)]
    assert f"restarting {name}, because it has not answered 5 checks in a row" in got.stderr
    for _ in range(4):  # the count starts again: the new process gets its time
        rig.run()
    assert rig.did() == []


def test_an_answer_of_any_kind_is_alive_and_starts_the_count_again(rig):
    hub = rig.services["hub"]
    hub.hangs = True
    for _ in range(4):
        rig.run()
    hub.hangs = False
    hub.code = 503  # a full disk, or Google gone: a restart would mend nothing
    hub.body = LOOP_LATE
    rig.services["brain-indexer"].code = 503
    for _ in range(7):
        rig.run()
    hub.hangs = True
    for _ in range(4):
        rig.run()
    assert rig.did() == []


def test_a_hub_with_a_loop_that_ended_is_restarted_too(rig):
    """It answers, but a background task crashed and nothing starts it again."""
    rig.services["hub"].code, rig.services["hub"].body = 503, LOOP_ENDED
    for _ in range(5):
        rig.run()
    assert rig.did() == [restart("hub")]


def test_a_slow_but_healthy_service_is_never_restarted(rig):
    hub = rig.services["hub"]
    hub.delay_s = 0.5  # late, within the time it is given
    for _ in range(7):
        rig.run()
    assert not (rig.data / "watchdog" / "events").exists()
    hub.delay_s = 0
    for _ in range(3):  # and now and then too slow: four misses, one answer
        hub.hangs = True
        for _ in range(4):
            rig.run()
        hub.hangs = False
        rig.run()
    assert rig.did() == []


def test_the_hub_can_read_what_the_alarm_about_any_service_leaves(rig):
    from hub.messages.attention import _HEARTBEAT

    for service in rig.services.values():
        service.hangs = True
    for _ in range(20):
        rig.run()
    lines = (rig.data / "heartbeat" / "alerts").read_text().splitlines()
    assert len(lines) == len(rig.services) == len(rig.ntfy.posts)
    assert all(_HEARTBEAT.match(x) for x in lines), lines


def test_a_repeated_hang_gets_two_restarts_an_hour_then_one_alert(rig):
    rig.services["hub"].hangs = True
    said = [rig.run().stderr for _ in range(20)]
    assert rig.did() == [restart("hub")] * 2
    assert sum("giving up on hub" in s for s in said) == 1
    assert rig.ntfy.posts == ["hub on the Mac Mini stays broken after 2 restarts in an hour."]
    # on record for the hub, once, the way the heartbeat's alarm is: it counts against the day's pushes
    [line] = (rig.data / "heartbeat" / "alerts").read_text().splitlines()
    assert line.split()[0].isdigit() and line.split()[1:] == ["hub"]
    # an hour later the two no longer count
    log = rig.data / "watchdog" / "hub.restarts"
    log.write_text("".join(f"{int(x) - 3601}\n" for x in log.read_text().split()))
    for _ in range(5):
        rig.run()
    assert rig.did() == [restart("hub")]


@pytest.mark.parametrize("mode", ["", "observe", "anything"])
def test_by_default_it_only_says_what_it_would_do(rig, mode):
    rig.services["hub"].hangs = True
    for _ in range(20):
        rig.run(mode)
    assert rig.did() == [] and rig.ntfy.posts == []
    assert not (rig.data / "heartbeat" / "alerts").exists()
    report = rig.script("report", HUB_WATCHDOG=mode).stdout
    assert report.startswith("watchdog mode: observe\n")
    assert report.count("would restart hub, because it has not answered 5 checks in a row") == 2
    assert report.count("would give up on hub and alert") == 1


@pytest.mark.parametrize("lock", ["deploy.lock", "restart.lock"])
def test_nothing_is_restarted_while_a_deploy_or_restart_runs(rig, lock):
    rig.services["hub"].hangs = True
    for _ in range(4):
        rig.run()
    (rig.data / lock).mkdir()
    for _ in range(8):
        rig.run()
    assert rig.did() == []
    (rig.data / lock).rmdir()
    for _ in range(4):  # the count starts again
        rig.run()
    assert rig.did() == []
    rig.run()
    assert rig.did() == [restart("hub")]


def test_a_lock_left_behind_does_not_switch_it_off_for_ever(rig):
    (rig.data / "deploy.lock").mkdir()
    old = time.time() - 2 * 3600
    os.utime(rig.data / "deploy.lock", (old, old))
    rig.services["hub"].hangs = True
    for _ in range(5):
        rig.run()
    assert rig.did() == [restart("hub")]


def test_nothing_is_restarted_right_after_a_boot(rig):
    rig.booted.write_text(str(int(time.time()) - 60))
    rig.services["hub"].hangs = True
    for _ in range(8):
        rig.run()
    assert rig.did() == []


def test_a_service_that_is_not_loaded_is_left_alone(rig):
    """A deploy boots it out, or he stopped it on purpose."""
    (rig.tmp / "loaded").write_text("")
    rig.services["hub"].hangs = True
    for _ in range(12):
        rig.run()
    assert rig.did() == []


def test_it_can_be_switched_off_from_prod_env_without_sourcing_it(rig):
    marker = rig.tmp / "ran"
    (rig.data / "prod.env").write_text(f'HUB_WATCHDOG="off"\nX=$(touch {marker})\n')
    rig.services["hub"].hangs = True
    for _ in range(6):
        rig.run("")
    assert rig.did() == [] and not marker.exists()
    assert not (rig.data / "watchdog").exists()
    for _ in range(5):
        rig.run("on")  # the environment wins
    assert rig.did() == [restart("hub")]


def test_the_installer_prints_by_default_and_the_job_runs_every_minute(tmp_path):
    out = subprocess.run(
        ["/bin/bash", str(ROOT / "integrations/launchd/install-watchdog.sh")],
        env={**os.environ, "AGENTS_DIR": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert out.returncode == 0 and "--load" in out.stdout
    assert list(tmp_path.iterdir()) == []
    plist = plistlib.loads(
        (ROOT / "integrations/launchd/com.agent-infra.watchdog.plist").read_bytes()
    )
    assert plist["StartInterval"] == 60 and plist["RunAtLoad"] is True
    assert "KeepAlive" not in plist
    assert set(plist["EnvironmentVariables"]) == {"PATH"}
    assert (ROOT / "scripts/watchdog.sh").stat().st_mode & stat.S_IXUSR
