"""`scripts/prod.sh restart <service>` (TASK-087): bootout -> wait until the job AND its ports are gone -> bootstrap -> wait for
/healthz. Never `launchctl kickstart -k` (the 2026-11-22 20:11 Errno 48 crash loop). Fakes only: a stateful fake launchctl, a
fake uv (only `ops ports|url` reach the real ops), a probe file per busy port, a fake curl."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from ops import health as hl
from ops import hold
from tests.scripts import fake_launchctl

ROOT = Path(__file__).resolve().parents[2]
PROD = ROOT / "scripts" / "prod.sh"


class Rig:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.bin, self.agents, self.data = tmp / "bin", tmp / "LaunchAgents", tmp / "data"
        for d in (self.bin, self.agents, self.data, tmp / "logs", tmp / "home"):
            d.mkdir(parents=True, exist_ok=True)
        self.log, self.state = tmp / "lclog", tmp / "lcstate"
        fake_launchctl.install(self.bin / "launchctl", self.state, self.log)
        # fake uv: `ops check` passes (the real check needs secrets), `ops ports|url` run the real ops
        (self.bin / "uv").write_text(
            "#!/bin/bash\n"
            'args=("$@"); i=0\n'
            'for a in "${args[@]}"; do [ "$a" = ops ] && break; i=$((i+1)); done\n'
            'rest=("${args[@]:$((i+1))}")\n'
            f'[ "${{rest[0]}}" = check ] && {{ [ -f "{tmp}/check_fails" ] && {{ echo "a secret is missing" >&2; exit 1; }}; exit 0; }}\n'
            f'PYTHONPATH={ROOT} exec {sys.executable} -m ops "${{rest[@]}}"\n'
        )
        (
            self.bin / "probe"
        ).write_text(  # busy while the file busy_<port> holds a positive number; each probe uses one
            f'#!/bin/sh\nf="{tmp}/busy_$1"\necho "$1" >> "{tmp}/probed"\n'
            f'[ "$1" = 7687 ] && [ -f "{tmp}/bolt_up" ] && [ -f "{self.state}/loaded/com.agent-infra.neo4j" ] && exit 0\n'
            '[ -f "$f" ] || exit 1\n'
            'n=$(cat "$f"); [ "$n" -gt 0 ] || exit 1\n[ "$n" = 999999 ] || echo $((n-1)) > "$f"\nexit 0\n'
        )
        (
            self.bin / "pgrep"
        ).write_text(  # a Neo4j JVM that outlives its sockets: matches while jvm_linger holds a positive number
            f'#!/bin/sh\necho "$*" >> "{tmp}/pgrep.log"\nf="{tmp}/jvm_linger"\n[ -f "$f" ] || exit 1\n'
            'n=$(cat "$f"); [ "$n" -gt 0 ] || exit 1\n[ "$n" = 999999 ] || echo $((n-1)) > "$f"\nexit 0\n'
        )
        (self.bin / "curl").write_text(
            f'#!/bin/sh\necho "$*" >> "{tmp}/curled"\n[ -f "{tmp}/unhealthy" ] && exit 22\nexit 0\n'
        )
        for f in self.bin.iterdir():
            f.chmod(0o755)
        (self.agents / "com.agent-infra.hub.plist").write_text("<plist/>")
        (self.state / "loaded").mkdir(parents=True, exist_ok=True)
        (self.state / "loaded" / "com.agent-infra.hub").write_text("")  # today: the hub is running

    def busy(self, port: int, probes: int) -> None:
        (self.tmp / f"busy_{port}").write_text(str(probes))

    def run(
        self, *args: str, real_timings: bool = False, cmd: str = "restart", **env: str
    ) -> subprocess.CompletedProcess[str]:
        e = {
            **os.environ, "PATH": f"{self.bin}:/usr/bin:/bin", "HOME": str(self.tmp / "home"),
            "AGENT_INFRA_DATA": str(self.data), "AGENT_INFRA_AGENTS": str(self.agents),
            "AGENT_INFRA_LOGS": str(self.tmp / "logs"), "LAUNCHD_PORT_PROBE": str(self.bin / "probe"), "PGREP": str(self.bin / "pgrep"),
            "CURL": str(self.bin / "curl"), "LAUNCHD_POLL_S": "0", "LAUNCHD_GONE_S": "2",
            "LAUNCHD_FREE_PORTS_S": "2", "LAUNCHD_HEALTHY_S": "2", "LAUNCHD_VERIFY_S": "0", **env,
        }  # fmt: skip
        if (
            real_timings
        ):  # the production poll/verify/wait defaults (1 s polls), not the test-speed ones
            for k in (
                "LAUNCHD_POLL_S",
                "LAUNCHD_GONE_S",
                "LAUNCHD_FREE_PORTS_S",
                "LAUNCHD_HEALTHY_S",
                "LAUNCHD_VERIFY_S",
            ):
                e.pop(k, None)
        return subprocess.run(
            ["bash", str(PROD), cmd, *args],
            env=e,
            capture_output=True,
            text=True,
            timeout=120,
        )

    def verbs(self) -> list[str]:
        t = self.log.read_text() if self.log.exists() else ""
        return [x.split()[1] for x in t.splitlines()]

    def probed(self) -> set[str]:
        f = self.tmp / "probed"
        return set(f.read_text().split()) if f.exists() else set()


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    return Rig(tmp_path)


def test_restart_boots_out_waits_for_the_ports_bootstraps_and_checks_healthz(rig):
    rig.busy(8700, 3)  # the old hub still holds both ports for a few polls
    rig.busy(8720, 5)
    r = rig.run("hub")
    assert r.returncode == 0, r.stdout + r.stderr
    v = rig.verbs()
    assert "kickstart" not in v and v.index("bootout") < v.index("bootstrap")
    assert rig.probed() >= {"8700", "8720"}  # both the private and the public port were waited for
    assert "http://127.0.0.1:8700/healthz" in (rig.tmp / "curled").read_text()
    assert "restarted, http://127.0.0.1:8700/healthz answers" in r.stdout


def test_a_port_that_never_frees_fails_before_the_bootstrap_and_says_the_hub_is_not_running(rig):
    rig.busy(8720, 999999)  # a stranger (or a wedged old hub) holds the public port
    r = rig.run("hub")
    assert r.returncode == 1 and "bootstrap" not in rig.verbs()
    assert "8720" in r.stderr and "NOT running" in r.stderr
    assert "booted out and is NOT running" in r.stdout
    assert (
        f"launchctl bootstrap gui/{os.getuid()}" in r.stderr
    )  # the command to start it once the port is free


def test_a_hub_that_loads_but_never_answers_is_reported_not_healthy(rig):
    (rig.tmp / "unhealthy").write_text("")
    r = rig.run("hub")
    assert r.returncode == 1 and "bootstrap" in rig.verbs()
    assert (
        "NOT serving" in r.stderr
        and "restarted but NOT healthy" in r.stdout
        and "scripts/prod.sh restart hub" in r.stderr
    )


def test_a_missing_plist_is_a_clear_refusal_and_nothing_is_booted_out(rig):
    (rig.agents / "com.agent-infra.hub.plist").unlink()
    r = rig.run("hub")
    assert r.returncode == 1 and "is missing" in r.stdout and rig.verbs() == []


@pytest.mark.guard
def test_the_restart_section_never_uses_kickstart_not_even_for_neo4j():
    s = PROD.read_text()
    section = s[s.index("  restart)") : s.index("  logs)")]
    body = "\n".join(x for x in section.splitlines() if not x.lstrip().startswith("#"))
    assert "kickstart" not in body and "launchd_reload" in body and "launchd_wait_healthy" in body


def test_ports_and_urls_come_from_ops(monkeypatch):
    assert hl.service_ports("hub") == [8700, 8720]
    assert hl.service_ports("hub", {"HUB_PUBLIC_PORT": "9000"}) == [8700, 9000]
    assert hl.service_ports("hub", {"HUB_PUBLIC_PORT": "junk"}) == [
        8700,
        8720,
    ]  # a bad value never widens or empties the wait
    assert hl.service_ports("brain-mcp") == [8710] and hl.service_ports("brain-indexer") == [8711]
    assert hl.service_url("hub") == "http://127.0.0.1:8700/healthz"


# ------------------------------------------------------------------ TASK-089 (087 S1 / S2)
def test_a_failing_check_means_not_restarted_and_exit_1(rig):
    (rig.tmp / "check_fails").write_text("")
    r = rig.run("hub")
    assert r.returncode == 1 and "NOT restarted (problems above)" in r.stdout
    assert rig.verbs() == []  # nothing was booted out
    # positive control: with the check passing the same call succeeds
    (rig.tmp / "check_fails").unlink()
    assert rig.run("hub").returncode == 0


def neo4j(rig: Rig) -> None:
    (rig.agents / "com.agent-infra.neo4j.plist").write_text("<plist/>")
    (rig.state / "loaded" / "com.agent-infra.neo4j").write_text("")
    (rig.tmp / "bolt_up").write_text("")  # bolt listens once the job is loaded again


def test_neo4j_restart_waits_for_its_three_ports_and_the_http_endpoint_without_kickstart(rig):
    neo4j(rig)
    for port in (7687, 7474, 7473):
        rig.busy(port, 3)  # the old JVM still holds all three for a few polls
    r = rig.run("neo4j")
    assert r.returncode == 0, r.stdout + r.stderr
    v = rig.verbs()
    assert "kickstart" not in v and v.index("bootout") < v.index("bootstrap")
    assert rig.probed() >= {"7687", "7474", "7473"}
    assert "http://127.0.0.1:7474/" in (rig.tmp / "curled").read_text()
    assert "neo4j: restarted, http://127.0.0.1:7474/ and bolt 7687 answer" in r.stdout


def test_neo4j_with_a_port_that_never_frees_or_no_answer_fails_clearly(rig):
    neo4j(rig)
    rig.busy(7687, 999999)
    r = rig.run("neo4j")
    assert r.returncode == 1 and "bootstrap" not in rig.verbs()
    assert "7687" in r.stderr and "booted out and is NOT running" in r.stdout
    (rig.tmp / "busy_7687").unlink()
    (rig.tmp / "unhealthy").write_text("")
    neo4j(
        rig
    )  # the failed run left it booted out (as the message says): load it again for the second case
    r = rig.run("neo4j")
    assert (
        r.returncode == 1 and "restarted but NOT healthy" in r.stdout and "NOT serving" in r.stderr
    )


def test_neo4j_not_under_our_agent_or_without_a_plist_is_refused_untouched(rig):
    r = rig.run("neo4j")  # nothing loaded for neo4j in the rig
    assert (
        r.returncode != 0 and "install-neo4j-agent.sh" in r.stderr and "bootout" not in rig.verbs()
    )
    (rig.state / "loaded" / "com.agent-infra.neo4j").write_text(
        ""
    )  # loaded but the plist file is gone
    r = rig.run("neo4j")
    assert r.returncode != 0 and "is missing" in r.stderr and "bootout" not in rig.verbs()


def test_neo4j_waits_for_the_jvm_to_exit_not_just_for_its_ports(rig):
    """TASK-099 (S1): bolt/http close BEFORE the JVM releases the store lock; a bootstrap in that window dies on the lock."""
    neo4j(rig)
    (rig.tmp / "jvm_linger").write_text(
        "4"
    )  # the JVM is still there for 4 more polls, with every port already free
    r = rig.run("neo4j")
    assert r.returncode == 0, r.stdout + r.stderr
    assert (rig.tmp / "pgrep.log").read_text().count(
        "org\\.neo4j\\.server"
    ) >= 5  # polled until it was gone
    assert (
        rig.tmp / "jvm_linger"
    ).read_text().strip() == "0"  # ... and bootstrap only came after that
    # the other services do not wait for a process pattern (only neo4j sets it)
    (rig.tmp / "pgrep.log").unlink()
    assert rig.run("hub").returncode == 0 and not (rig.tmp / "pgrep.log").exists()


def test_a_jvm_that_never_exits_fails_before_the_bootstrap_with_a_clear_message(rig):
    neo4j(rig)
    (rig.tmp / "jvm_linger").write_text("999999")
    r = rig.run("neo4j", LAUNCHD_PROC_GONE_S="1")
    assert r.returncode == 1 and "bootstrap" not in rig.verbs()
    assert (
        "org\\.neo4j\\.server" in r.stderr
        and "NOT running" in r.stderr
        and "launchctl bootstrap" in r.stderr
    )
    assert "booted out and is NOT running" in r.stdout


def test_neo4j_is_only_restarted_when_bolt_answers_not_just_http(rig):
    neo4j(rig)
    (rig.tmp / "bolt_up").unlink()  # http answers (fake curl), bolt never listens
    r = rig.run("neo4j", LAUNCHD_HEALTHY_S="1")
    assert (
        r.returncode == 1
        and "bolt 7687 is NOT answering" in r.stdout
        and "nothing listens on 127.0.0.1:7687" in r.stderr
    )


@pytest.mark.serial
def test_a_hub_that_stops_cleanly_restarts_in_under_three_seconds_with_the_production_timings(rig):
    """Since eng2-hub-reload the hub stops in <2 s and frees its ports at once, so `prod.sh restart hub` has nothing to wait out: with
    the real poll/verify defaults the script itself must add no hidden sleeps (guard against a regression to the ~35-45 s reloads)."""
    t = time.monotonic()
    r = rig.run("hub", real_timings=True)
    took = time.monotonic() - t
    assert r.returncode == 0, r.stdout + r.stderr
    assert took < 3.0, f"restart took {took:.1f}s"


# ------------------------------------------------------------------------------------------- OFF-NOTES: stop | start


def off_note(rig: Rig) -> dict | None:
    path = rig.data / "run" / "off" / "com.agent-infra.hub.json"
    return json.loads(path.read_text()) if path.exists() else None


def test_stop_writes_an_open_note_and_start_takes_it_away(rig):
    own = str(
        rig.data / "run" / "off"
    )  # prod.sh derives this from the data folder when nothing else is said
    refused = rig.run("hub", cmd="stop", AGENT_INFRA_OFF_DIR=own)
    assert refused.returncode != 0 and "--why" in refused.stderr and off_note(rig) is None
    assert (rig.state / "loaded" / "com.agent-infra.hub").exists()
    r = rig.run("hub", "--why", "moving the database", cmd="stop", AGENT_INFRA_OFF_DIR=own)
    assert r.returncode == 0, r.stderr
    got = off_note(rig)
    assert got and got["until"] is None and got["why"] == "moving the database"
    assert not (rig.state / "loaded" / "com.agent-infra.hub").exists()
    r = rig.run("hub", cmd="start", AGENT_INFRA_OFF_DIR=own)
    assert r.returncode == 0, r.stderr
    assert off_note(rig) is None and (rig.state / "loaded" / "com.agent-infra.hub").exists()


def test_stop_of_a_job_that_does_not_exist_is_refused(rig):
    for name in ("nothing", "../hub", ""):
        r = rig.run(name, "--why", "x", cmd="stop")
        assert r.returncode != 0 and off_note(rig) is None, name


@pytest.mark.parametrize("cmd", ["restart", "stop", "start"])
def test_nobody_restarts_or_stops_while_a_deploy_is_at_work_but_the_deploy_itself(rig, cmd):
    args = ["hub", "--why", "x"] if cmd == "stop" else ["hub"]
    rig.data.mkdir(parents=True, exist_ok=True)
    fd = hold.take(str(rig.data))
    assert fd is not None
    try:
        r = rig.run(*args, cmd=cmd)
        assert r.returncode != 0 and "a deploy is at work" in r.stderr and rig.verbs() == []
        assert off_note(rig) is None
        r = rig.run(*args, cmd=cmd, AGENT_INFRA_HELD="123")  # the deploy's own child
        assert r.returncode == 0, r.stderr
    finally:
        os.close(fd)


def test_a_stop_that_does_not_happen_leaves_no_note(rig):
    stuck = rig.bin / "stuck"
    stuck.write_text(f'#!/bin/sh\n[ "$1" = bootout ] && exit 5\nexec "{rig.bin}/launchctl" "$@"\n')
    stuck.chmod(0o755)
    r = rig.run(
        "hub",
        "--why",
        "x",
        cmd="stop",
        LAUNCHCTL=str(stuck),
        AGENT_INFRA_OFF_DIR=str(rig.data / "run" / "off"),
    )
    assert r.returncode != 0 and "bootout failed" in r.stderr and off_note(rig) is None
