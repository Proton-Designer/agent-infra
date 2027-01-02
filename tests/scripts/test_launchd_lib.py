"""integrations/launchd/lib.sh launchd_reload (TASK-071) with the stateful fake launchctl, plus the installers that use it.
Live bug: install-hub-node.sh -> 'Bootstrap failed: 5: Input/output error' right after its bootout."""

from __future__ import annotations

import json
import os
import re
import signal
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest

from ops import offnote, supervise
from tests.scripts import fake_launchctl

ROOT = Path(__file__).resolve().parents[2]
LIB = ROOT / "integrations" / "launchd" / "lib.sh"
LABEL = "com.agent-infra.demo"


class Rig:
    def __init__(self, tmp: Path) -> None:
        self.tmp, self.state, self.log = tmp, tmp / "lcstate", tmp / "lclog"
        self.bin = tmp / "bin"
        self.bin.mkdir()
        fake_launchctl.install(self.bin / "launchctl", self.state, self.log)
        self.plist = tmp / f"{LABEL}.plist"
        self.plist.write_text("<plist/>")

    def flag(self, name: str, value: str = "") -> None:
        (self.state / name).write_text(value)

    def load(self) -> None:
        (self.state / "loaded").mkdir(parents=True, exist_ok=True)
        (self.state / "loaded" / LABEL).write_text("")

    def lines(self, verb: str) -> list[str]:
        t = self.log.read_text() if self.log.exists() else ""
        return [x for x in t.splitlines() if x.startswith(f"launchctl {verb} ")]

    def reload(self, *extra: str, **env: str) -> subprocess.CompletedProcess[str]:
        e = {
            **os.environ, "LAUNCHCTL": str(self.bin / "launchctl"), "LAUNCHD_POLL_S": "0",
            "LAUNCHD_GONE_S": "1", "LAUNCHD_VERIFY_S": "1", **env,
        }  # fmt: skip
        return subprocess.run(
            ["bash", "-c", f'. "{LIB}"; launchd_reload "$@"', "x", LABEL, str(self.plist), *extra],
            env=e, capture_output=True, text=True, timeout=60,
        )  # fmt: skip


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    return Rig(tmp_path)


def test_fresh_install_bootstraps_once_and_verifies(rig):
    r = rig.reload()
    assert r.returncode == 0 and r.stderr == ""
    assert len(rig.lines("bootstrap")) == 1 and (rig.state / "loaded" / LABEL).exists()


def test_reload_over_a_loaded_job_boots_it_out_first(rig):
    rig.load()
    r = rig.reload()
    assert r.returncode == 0, r.stderr
    log = rig.log.read_text()
    assert log.index("bootout") < log.index("bootstrap")


def test_a_job_that_is_not_loaded_is_not_an_error_for_bootout(rig):
    # the fake's bootout exits 3 for an unknown job, like launchd
    assert rig.reload().returncode == 0 and rig.lines("bootout")


def test_eio_then_success_is_retried(rig):
    rig.load()
    rig.flag("eio", "1")
    r = rig.reload()
    assert r.returncode == 0, r.stderr
    assert len(rig.lines("bootstrap")) == 2


def test_eio_on_every_try_but_the_last_still_succeeds_and_one_more_fails(rig):
    rig.flag("eio", "2")  # positive control: the 3rd try is allowed to win
    assert rig.reload().returncode == 0 and len(rig.lines("bootstrap")) == 3
    (rig.state / "loaded" / LABEL).unlink()
    rig.flag("eio", "3")  # three EIOs: give up, say so
    r = rig.reload()
    assert r.returncode == 1 and len(rig.lines("bootstrap")) == 6
    assert (
        f"bootstrap of {LABEL} failed 3 times" in r.stderr
        and f"launchctl bootstrap gui/{os.getuid()} {rig.plist}" in r.stderr
    )


def test_always_failing_bootstrap_exits_1_with_the_manual_command(rig):
    rig.flag("always_fail")
    r = rig.reload()
    assert (
        r.returncode == 1
        and "Input/output error" in r.stderr
        and "by hand" in r.stderr
        and "NOT running" in r.stderr
    )


@pytest.mark.guard
def test_the_default_wait_for_the_old_job_outlasts_launchds_20s_exit_timeout():
    s = LIB.read_text()
    m = re.search(r"LAUNCHD_GONE_S:-(\d+)", s)
    assert m and int(m.group(1)) >= 25


def test_tries_is_configurable(rig):
    rig.flag("always_fail")
    rig.reload(LAUNCHD_TRIES="5")
    assert len(rig.lines("bootstrap")) == 5


def test_never_gone_fails_without_bootstrapping(rig):
    rig.load()
    rig.flag("never_gone")
    r = rig.reload()
    assert r.returncode == 1 and "still loaded 1s after bootout" in r.stderr
    assert (
        "NOT running" in r.stderr
        and f"launchctl bootstrap gui/{os.getuid()} {rig.plist}" in r.stderr
    )
    assert rig.lines("bootstrap") == []


def test_a_job_that_takes_a_few_polls_to_go_is_waited_for(rig):
    rig.load()
    rig.flag("gone_after", "3")
    r = rig.reload()
    assert r.returncode == 0, r.stderr
    assert len(rig.lines("print")) >= 5 and len(rig.lines("bootstrap")) == 1


def test_already_loaded_counts_as_success(rig):
    rig.load()
    rig.flag("already")
    assert rig.reload().returncode == 0


def test_bootstrap_that_loads_nothing_is_caught_by_the_verify(rig):
    rig.flag("noop")
    r = rig.reload()
    assert (
        r.returncode == 1 and "not loaded after bootstrap" in r.stderr and "NOT running" in r.stderr
    )


def test_loaded_but_not_running_only_warns_and_scheduled_jobs_do_not(rig):
    rig.flag("not_running")
    r = rig.reload()
    assert r.returncode == 0 and "loaded but not running" in r.stderr
    r = rig.reload("--scheduled")
    assert r.returncode == 0 and r.stderr == ""


# ---- the installers use it (no raw bootstrap left) ----

INSTALLERS = [
    "install-hub-node.sh",
    "install-mini-worker.sh",
    "install-selftest.sh",
    "install-tailscaled.sh",
    "install-neo4j-agent.sh",
]


@pytest.mark.guard
@pytest.mark.parametrize("name", INSTALLERS)
def test_every_installer_sources_the_lib_and_calls_launchd_reload(name):
    s = (ROOT / "integrations" / "launchd" / name).read_text()
    assert 'lib.sh"' in s and "launchd_reload" in s
    assert not re.search(r"(launchctl|\$LAUNCHCTL\"?)\s+bootstrap", s), (
        f"{name} still has a raw bootstrap"
    )


@pytest.mark.guard
def test_prod_sh_installs_and_restarts_through_the_helper():
    s = (ROOT / "scripts" / "prod.sh").read_text()
    assert "launchd_reload" in s and not re.search(r"launchctl bootstrap", s)


def run_installer(
    rig: Rig, name: str, home: Path, *args: str, **env: str
) -> subprocess.CompletedProcess[str]:
    (rig.bin / "uv").write_text("#!/bin/sh\nexit 0\n")
    (rig.bin / "uv").chmod(0o755)
    e = {
        **os.environ, "HOME": str(home), "PATH": f"{rig.bin}:/usr/bin:/bin", "LAUNCHD_POLL_S": "0",
        "LAUNCHD_GONE_S": "1", "LAUNCHD_VERIFY_S": "0", **env,
    }  # fmt: skip
    return subprocess.run(
        ["bash", str(ROOT / "integrations" / "launchd" / name), *args],
        env=e,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_mini_worker_installer_survives_an_eio_after_bootout(rig, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (rig.state / "loaded").mkdir(parents=True)
    (rig.state / "loaded" / "com.agent-infra.mini-worker").write_text("")
    rig.flag("eio", "2")
    r = run_installer(rig, "install-mini-worker.sh", home)
    assert r.returncode == 0, r.stdout + r.stderr
    assert len(rig.lines("bootstrap")) == 3
    rig.flag("always_fail")
    (rig.state / "loaded" / "com.agent-infra.mini-worker").unlink()
    r = run_installer(rig, "install-mini-worker.sh", home)
    assert r.returncode == 1 and "failed 3 times" in r.stderr and "installed" not in r.stdout


@pytest.mark.macos  # it installs brew's /opt/homebrew/opt/tailscale, a path only a Mac has
def test_tailscaled_installer_survives_an_eio_after_bootout(rig, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    if not Path("/opt/homebrew/opt/tailscale/bin/tailscaled").exists():
        pytest.skip("the installer insists on brew's tailscaled binary")
    rig.flag("eio", "1")
    r = run_installer(rig, "install-tailscaled.sh", home)
    assert r.returncode == 0, r.stdout + r.stderr
    assert len(rig.lines("bootstrap")) == 2


def test_hub_node_installer_survives_an_eio_after_bootout(rig, tmp_path):
    home = tmp_path / "home"
    (home / ".local" / "bin").mkdir(parents=True)
    for n in ("claude", "tmux"):
        (home / ".local" / "bin" / n).write_text("#!/bin/sh\n")
        (home / ".local" / "bin" / n).chmod(0o755)
    rig.flag("eio", "1")
    r = run_installer(
        rig,
        "install-hub-node.sh",
        home,
        "mini",
        RESOLVER_SHELL="sh -c",
        RESOLVE_DIRS=str(home / ".local" / "bin"),
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert len(rig.lines("bootstrap")) == 2


# ---- TASK-087: the hub restart without the port race ----


def listener() -> tuple[socket.socket, int]:
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(
        512
    )  # a big backlog: the probe connections must not fill it (a full backlog looks like a closed port)
    return srv, srv.getsockname()[1]


def test_a_held_port_is_waited_for_and_the_bootstrap_comes_after_it_frees(rig):
    rig.load()
    srv, port = listener()
    t0 = time.monotonic()
    threading.Timer(1.5, srv.close).start()  # the old process lets go after 1.5 s
    r = rig.reload(LAUNCHD_FREE_PORTS=str(port), LAUNCHD_FREE_PORTS_S="20", LAUNCHD_POLL_S="0.1")
    assert r.returncode == 0, r.stderr
    assert time.monotonic() - t0 >= 1.4  # it really waited
    assert len(rig.lines("bootstrap")) == 1


def test_a_port_that_never_frees_fails_without_bootstrapping_and_says_the_service_is_down(rig):
    rig.load()
    srv, port = listener()
    try:
        r = rig.reload(LAUNCHD_FREE_PORTS=f"{port}", LAUNCHD_FREE_PORTS_S="1", LAUNCHD_POLL_S="0.1")
    finally:
        srv.close()
    assert r.returncode == 1 and rig.lines("bootstrap") == []
    assert f"{port}" in r.stderr and "NOT running" in r.stderr and "lsof -nP" in r.stderr
    assert f"launchctl bootstrap gui/{os.getuid()} {rig.plist}" in r.stderr
    assert not (
        rig.state / "loaded" / LABEL
    ).exists()  # booted out, and we said so; nothing was killed


def test_a_free_port_costs_nothing_and_every_listed_port_is_checked(rig):
    srv, busy = listener()
    free_srv, free = listener()
    free_srv.close()  # a port nobody listens on
    try:
        assert (
            rig.reload(LAUNCHD_FREE_PORTS=str(free), LAUNCHD_FREE_PORTS_S="1").returncode == 0
        )  # positive control
        r = rig.reload(
            LAUNCHD_FREE_PORTS=f"{free} {busy}", LAUNCHD_FREE_PORTS_S="1", LAUNCHD_POLL_S="0.1"
        )
        assert (
            r.returncode == 1
            and str(busy) in r.stderr
            and str(free) not in r.stderr.split("lsof")[0]
        )
    finally:
        srv.close()


def healthy(
    rig: Rig, url: str, *, up_after: int, secs: str = "5"
) -> subprocess.CompletedProcess[str]:
    curl = rig.tmp / "curl"
    n = rig.tmp / "curl_n"
    curl.write_text(
        f'#!/bin/sh\nn=$(cat "{n}" 2>/dev/null || echo 0); n=$((n+1)); echo $n > "{n}"\n[ "$n" -gt {up_after} ]\n'
    )
    curl.chmod(0o755)
    e = {**os.environ, "CURL": str(curl), "LAUNCHD_POLL_S": "0", "LAUNCHD_HEALTHY_S": secs}
    return subprocess.run(
        ["bash", "-c", f'. "{LIB}"; launchd_wait_healthy com.agent-infra.hub "$1"', "x", url],
        env=e, capture_output=True, text=True, timeout=60,
    )  # fmt: skip


def test_wait_healthy_retries_until_the_url_answers(rig):
    r = healthy(rig, "http://127.0.0.1:8700/healthz", up_after=3)
    assert r.returncode == 0 and (rig.tmp / "curl_n").read_text().strip() == "4"


def test_wait_healthy_failure_says_not_serving_and_names_the_restart_command(rig):
    r = healthy(rig, "http://127.0.0.1:8700/healthz", up_after=10**9, secs="1")
    assert (
        r.returncode == 1
        and "NOT serving" in r.stderr
        and "scripts/prod.sh restart hub" in r.stderr
    )
    assert "http://127.0.0.1:8700/healthz" in r.stderr and "hub.err.log" in r.stderr


def fake_pgrep(rig: Rig, linger: int) -> Path:
    f = rig.tmp / "linger"
    f.write_text(str(linger))
    g = rig.tmp / "pgrep"
    g.write_text(
        f'#!/bin/sh\necho "$*" >> "{rig.tmp}/pgrep.log"\nn=$(cat "{f}"); [ "$n" -gt 0 ] || exit 1\n'
        f'[ "$n" = 999999 ] || echo $((n-1)) > "{f}"\nexit 0\n'
    )
    g.chmod(0o755)
    return g


def test_a_lingering_process_is_waited_for_before_the_bootstrap(rig):
    rig.load()
    g = fake_pgrep(rig, 3)
    r = rig.reload(
        LAUNCHD_GONE_PATTERN="org\\.neo4j\\.server", PGREP=str(g), LAUNCHD_PROC_GONE_S="10"
    )
    assert r.returncode == 0, r.stderr
    assert (rig.tmp / "pgrep.log").read_text().count("-f org") == 4 and len(
        rig.lines("bootstrap")
    ) == 1
    assert (rig.tmp / "linger").read_text().strip() == "0"
    # without the pattern pgrep is never asked (positive control: the other installers are unchanged)
    (rig.tmp / "pgrep.log").unlink()
    assert rig.reload(PGREP=str(g)).returncode == 0 and not (rig.tmp / "pgrep.log").exists()


def test_a_process_that_never_exits_fails_without_bootstrapping(rig):
    rig.load()
    g = fake_pgrep(rig, 999999)
    r = rig.reload(
        LAUNCHD_GONE_PATTERN="org\\.neo4j\\.server", PGREP=str(g), LAUNCHD_PROC_GONE_S="1"
    )
    assert r.returncode == 1 and rig.lines("bootstrap") == []
    assert (
        "still running 1s after" in r.stderr
        and "NOT running" in r.stderr
        and f"launchctl bootstrap gui/{os.getuid()} {rig.plist}" in r.stderr
    )


def test_wait_listening_waits_for_the_port_and_names_the_restart_command(rig):
    srv, port = listener()
    srv.close()  # nothing listens yet
    e = {**os.environ, "LAUNCHD_POLL_S": "0.1"}
    r = subprocess.run(
        ["bash", "-c", f'. "{LIB}"; launchd_wait_listening com.agent-infra.neo4j {port} 1'],
        env=e,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert (
        r.returncode == 1
        and "NOT serving" in r.stderr
        and "scripts/prod.sh restart neo4j" in r.stderr
    )
    srv2 = socket.socket()
    srv2.bind(("127.0.0.1", 0))
    srv2.listen(512)
    try:
        r = subprocess.run(
            [
                "bash",
                "-c",
                f'. "{LIB}"; launchd_wait_listening com.agent-infra.neo4j {srv2.getsockname()[1]} 5',
            ],
            env=e,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert r.returncode == 0  # positive control
    finally:
        srv2.close()


# ----------------------------------------------------------------------------- leftovers of the old job (BRAIN-MCP-ORPHANS)
def job_with_a_grandchild(rig: Rig) -> tuple[subprocess.Popen[str], int]:
    """A fake loaded job: `launchctl print` names a real shell's pid; the shell has a child that ignores SIGTERM."""
    rig.load()
    job = subprocess.Popen(
        ["/bin/sh", "-c", "trap '' TERM; sleep 60 >/dev/null & echo $!; wait"],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert job.stdout
    child = int(job.stdout.readline())
    real = rig.bin / "launchctl.fake"
    (rig.bin / "launchctl").rename(real)
    (rig.bin / "launchctl").write_text(
        f'#!/bin/bash\nif [ "$1" = print ]; then "{real}" "$@" >/dev/null && echo "	pid = {job.pid}"; exit; fi\n'
        f'[ "$1" = bootout ] && kill -KILL {job.pid} 2>/dev/null\nexec "{real}" "$@"\n'
    )
    (rig.bin / "launchctl").chmod(0o755)
    return job, child


def running(pid: int) -> bool:
    r = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    return r.returncode == 0 and not r.stdout.strip().startswith("Z")


def test_a_service_written_down_by_supervise_is_reaped_although_it_hangs_under_no_job(rig):
    """ONE-HUB 1c: a wrapper killed alone leaves the service with parent 1 and the port; the record is what finds it."""
    rig.load()
    # it ignores SIGTERM, so that the reap's KILL is what ends it (the asking first: the test of its own below)
    left = subprocess.Popen(["/bin/sh", "-c", "trap '' TERM; echo up; exec sleep 60"], stdout=subprocess.PIPE, text=True, start_new_session=True)  # fmt: skip
    assert left.stdout and left.stdout.readline().strip() == "up"
    stranger = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)
    try:
        table = supervise.processes()
        run = rig.tmp / "run"
        supervise.write_record(str(run / "demo.json"), [
            {"pgid": left.pid, "start": table[left.pid][1]},
            {"pgid": stranger.pid, "start": table[stranger.pid][1] - 100},  # the number belongs to somebody else by now
        ])  # fmt: skip
        # reaped here, or it stays a zombie under the test
        threading.Thread(target=left.wait, daemon=True).start()
        r = rig.reload(LAUNCHD_REAP="1", LAUNCHD_REAP_S="1", AGENT_INFRA_DATA=str(rig.tmp))
        assert r.returncode == 0, r.stderr
        assert "left processes behind" in r.stderr and str(left.pid) in r.stderr
        assert not running(left.pid) and running(stranger.pid) and rig.lines("bootstrap")
    finally:
        for p in (left, stranger):
            if p.poll() is None:
                p.kill()
                p.wait()


def test_a_number_reused_by_a_stranger_after_a_clean_stop_is_left_alone(rig):
    """The recorded number comes round again as a group whose leader has already gone: nothing there could tell them apart, so
    a clean stop takes the number out of the record."""
    rig.load()
    shell = subprocess.Popen(
        ["/bin/sh", "-c", "sleep 60 >/dev/null & echo $!"],
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    assert shell.stdout
    stranger = int(shell.stdout.readline())
    shell.wait()  # the group's leader is gone, a member lives on
    try:
        record = str(rig.tmp / "run" / "demo.json")
        # as the service wrote it when it started
        supervise.write_record(record, [{"pgid": shell.pid, "start": 0.0}])
        # without the forget below it would be taken for ours
        assert supervise.left_over(supervise.read_record(record))
        supervise.forget(record, shell.pid)  # as run() does at the group's end
        r = rig.reload(LAUNCHD_REAP="1", LAUNCHD_REAP_S="1", AGENT_INFRA_DATA=str(rig.tmp))
        assert r.returncode == 0, r.stderr
        assert running(stranger) and "left processes behind" not in r.stderr
    finally:
        if running(stranger):
            os.kill(stranger, signal.SIGKILL)


def test_a_left_over_service_is_asked_to_stop_before_it_is_killed(rig):
    rig.load()
    mark = rig.tmp / "asked"
    code = f"trap 'touch {mark}; exit 0' TERM; echo up; while :; do sleep 0.1; done"
    left = subprocess.Popen(
        ["/bin/sh", "-c", code], stdout=subprocess.PIPE, text=True, start_new_session=True
    )
    assert left.stdout and left.stdout.readline().strip() == "up"
    try:
        supervise.write_record(
            str(rig.tmp / "run" / "demo.json"),
            [{"pgid": left.pid, "start": supervise.processes()[left.pid][1]}],
        )
        threading.Thread(target=left.wait, daemon=True).start()
        r = rig.reload(LAUNCHD_REAP="1", LAUNCHD_REAP_S="5", AGENT_INFRA_DATA=str(rig.tmp))
        assert r.returncode == 0, r.stderr
        assert mark.exists() and "left processes behind" not in r.stderr
    finally:
        if left.poll() is None:
            left.kill()


def test_what_the_old_job_leaves_behind_is_killed_loudly_before_the_bootstrap(rig):
    job, child = job_with_a_grandchild(rig)
    try:
        r = rig.reload(LAUNCHD_REAP="1", LAUNCHD_REAP_S="1")
        job.wait(timeout=10)
        assert r.returncode == 0, r.stderr
        assert "left processes behind" in r.stderr and str(child) in r.stderr
        assert not running(child) and rig.lines("bootstrap")
    finally:
        if running(child):
            os.kill(child, 9)


def test_without_reap_the_old_jobs_processes_are_not_touched(rig):
    job, child = job_with_a_grandchild(rig)
    try:
        assert rig.reload().returncode == 0
        assert running(child)
    finally:
        os.kill(child, 9)
        job.wait(timeout=10)


@pytest.mark.parametrize("pid", ["0", "1"])
def test_a_pid_whose_tree_is_every_process_is_never_reaped(rig, pid):
    rig.load()
    real = rig.bin / "launchctl.fake"
    (rig.bin / "launchctl").rename(real)
    (rig.bin / "launchctl").write_text(
        f'#!/bin/bash\nif [ "$1" = print ]; then "{real}" "$@" >/dev/null && echo "pid = {pid}"; exit; fi\nexec "{real}" "$@"\n'
    )
    (rig.bin / "launchctl").chmod(0o755)
    # a fake `kill` and `ps` would be bypassed by builtins: the listing function itself must never be reached
    marker = rig.tmp / "listed"
    r = subprocess.run(
        ["bash", "-c", f'. "{LIB}"; launchd_tree() {{ : > "{marker}"; }}; launchd_reload "$@"', "x", LABEL, str(rig.plist)],
        env={**os.environ, "LAUNCHCTL": str(rig.bin / "launchctl"), "LAUNCHD_POLL_S": "0", "LAUNCHD_VERIFY_S": "1", "LAUNCHD_REAP": "1"},
        capture_output=True, text=True, timeout=30,
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    assert not marker.exists() and rig.lines("bootstrap")


@pytest.mark.guard
def test_prod_restart_and_install_ask_for_the_reap():
    s = (ROOT / "scripts" / "prod.sh").read_text()
    # install, start, restart, and the last try after a failed rollback
    assert sum("LAUNCHD_REAP=1" in line for line in s.splitlines()) == 4


def test_another_programs_label_without_its_own_data_folder_finds_no_record(rig):
    """The live data folder is the default: a copy's `.hub` job reloaded without AGENT_INFRA_DATA would reap the live hub."""
    home = rig.tmp / "home"
    run = home / "Library" / "Application Support" / "agent-infra" / "run"
    mine = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)
    try:
        supervise.write_record(
            str(run / "hub.json"), [{"pgid": mine.pid, "start": supervise.processes()[mine.pid][1]}]
        )
        env = {k: v for k, v in os.environ.items() if k != "AGENT_INFRA_DATA"} | {"HOME": str(home)}
        for label, found in (
            ("com.agent-infra.hub", str(mine.pid)),
            ("com.agent-infra-drill.hub", ""),
        ):
            out = subprocess.run(["bash", "-c", f'. "{LIB}"; launchd_recorded "$1"', "x", label], env=env, capture_output=True, text=True, timeout=30)  # fmt: skip
            assert out.stdout.split("|")[0].strip() == found, (label, out.stderr)
    finally:
        mine.kill()


def test_the_record_is_found_by_the_services_name_whatever_stands_before_it(rig):
    run = rig.tmp / "run"
    mine = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)
    try:
        supervise.write_record(
            str(run / "hub.json"), [{"pgid": mine.pid, "start": supervise.processes()[mine.pid][1]}]
        )
        for label in ("com.agent-infra.hub", "com.agent-infra-drill.hub"):
            out = subprocess.run(["bash", "-c", f'. "{LIB}"; launchd_recorded "$1"', "x", label], env={**os.environ, "AGENT_INFRA_DATA": str(rig.tmp)}, capture_output=True, text=True, timeout=30)  # fmt: skip
            assert out.stdout.split("|")[0] == str(mine.pid), (label, out.stderr)
    finally:
        mine.kill()
        mine.wait()


# ------------------------------------------------------------------------------------- OFF-NOTES around a reload


def the_note(rig: Rig) -> dict | None:
    path = rig.tmp / "off" / f"{LABEL}.json"
    return json.loads(path.read_text()) if path.exists() else None


def test_a_good_reload_leaves_no_note_and_a_failed_one_says_the_job_should_run(rig):
    off = str(rig.tmp / "off")
    assert rig.reload(AGENT_INFRA_OFF_DIR=off).returncode == 0 and the_note(rig) is None
    rig.flag("always_fail")
    r = rig.reload(AGENT_INFRA_OFF_DIR=off, LAUNCHD_WHY="test")
    assert r.returncode == 1, r.stderr
    got = the_note(rig)
    assert got and got["why"] == "the reload failed" and not offnote.counts(got)


def test_a_reload_that_is_killed_half_way_leaves_a_note_that_says_nothing(rig):
    """The shell that wrote it is gone: whoever loads missing jobs must not be held back by what it left."""
    off = str(rig.tmp / "off")
    seen = rig.tmp / "seen"
    script = f'. "{LIB}"; launchd_swap() {{ cp "{off}/{LABEL}.json" "{seen}"; kill -KILL $$; }}; launchd_reload "$@"'
    r = subprocess.run(["bash", "-c", script, "x", LABEL, str(rig.plist)], env={**os.environ, "AGENT_INFRA_OFF_DIR": off}, capture_output=True, text=True, timeout=30)  # fmt: skip
    assert r.returncode == -signal.SIGKILL
    during, left = json.loads(seen.read_text()), the_note(rig)
    assert during["why"] == "reload" and during["until"] > time.time() + 500
    assert left and not offnote.counts(left)
