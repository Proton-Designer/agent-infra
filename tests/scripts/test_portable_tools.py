"""The helpers of integrations/launchd/lib.sh for tools that differ between macOS and Linux: the same answer on both, and on macOS
the very command the scripts used before. Then the two rules that keep it so: no script calls such a tool past the helpers, and
no `ps` that reads command lines can be cut to the width of a terminal."""

from __future__ import annotations

import ast
import os
import plistlib
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import pytest

from hub_channel import standdown
from hub_teams import launcher
from ops import health
from tests.launchd_lib import LIB, call

ROOT = LIB.parents[2]


# ------------------------------------------------------------------------------------------------ the same answer everywhere
def test_a_plist_is_read_for_real(tmp_path):
    good, bad = tmp_path / "good.plist", tmp_path / "bad.plist"
    good.write_bytes(plistlib.dumps({"Label": "x & <y>"}))
    bad.write_text("<plist><dict><key>Label</key></plist>")
    assert call("plist_lint", good).returncode == 0
    assert call("plist_lint", bad).returncode != 0
    assert call("plist_lint", tmp_path / "missing.plist").returncode != 0


@pytest.mark.parametrize(
    ("value", "said"),
    [(True, "true"), (False, "false"), ({"SuccessfulExit": False}, "SuccessfulExit"), (30, "30")],
)
def test_a_plist_value_is_printed_as_plutil_does(tmp_path, value, said):
    f = tmp_path / "x.plist"
    f.write_bytes(plistlib.dumps({"KeepAlive": value}))
    assert call("plist_raw", f, "KeepAlive").stdout.strip() == said
    missing = call("plist_raw", f, "RunAtLoad")
    assert missing.returncode != 0


@pytest.mark.parametrize("mode", [0o700, 0o755, 0o600, 0o1700, 0o000])
def test_a_mode_is_the_nine_permission_bits(tmp_path, mode):
    d = tmp_path / "d"
    d.mkdir()
    d.chmod(mode)
    try:
        assert call("file_mode", d).stdout == f"{mode & 0o777:o}\n"
    finally:
        d.chmod(0o700)
    assert call("file_mode", tmp_path / "missing").returncode != 0


@pytest.mark.parametrize("zone", ["UTC", "America/Chicago", "Asia/Kolkata"])
@pytest.mark.parametrize("hour", ["4", "23"])
def test_an_hour_of_today_is_local_time(zone, hour):
    now = 1_767_000_000
    got = call("epoch_today_at", now, hour, env={**os.environ, "TZ": zone})
    day = subprocess.run(
        [sys.executable, "-c", f"import time; print(time.strftime('%Y-%m-%d', time.localtime({now})), time.strftime('%Y-%m-%d %H:%M:%S', time.localtime({got.stdout})))"],
        env={**os.environ, "TZ": zone}, capture_output=True, text=True,
    ).stdout.split()  # fmt: skip
    assert day == [day[0], day[0], f"{int(hour):02d}:00:00"], got.stderr


def test_the_start_time_ps_prints_becomes_an_epoch(tmp_path):
    env = {**os.environ, "LC_ALL": "C"}
    started = subprocess.run(
        ["ps", "-o", "lstart=", "-p", str(os.getpid())], capture_output=True, text=True, env=env
    ).stdout
    got = int(call("epoch_of_start", " ".join(started.split())).stdout)
    want = datetime.strptime(" ".join(started.split()), "%a %b %d %H:%M:%S %Y").timestamp()
    assert got == want and got <= time.time()
    assert call("epoch_of_start", "").returncode != 0


def test_the_time_of_a_file_is_read_in_the_asked_format(tmp_path):
    f = tmp_path / "a b"
    f.write_text("")
    at = datetime(2000, 1, 1, 0, 7).timestamp()
    os.utime(f, (at, at))
    assert call("file_time", f, "%Y-%m-%d %H:%M").stdout == "2000-01-01 00:07\n"
    assert call("file_time", tmp_path / "missing", "%Y").returncode != 0


# ------------------------------------------------------------------------------------------------ on macOS: the command as it was
def test_on_macos_each_helper_is_exactly_the_macos_command(tmp_path):
    for tool in ("plutil", "stat", "date"):
        f = tmp_path / tool
        f.write_text(f'#!/bin/sh\n{{ echo "{tool} LC_ALL=${{LC_ALL-}}"; printf "<%s>" "$@"; }}\nexit 7\n')  # fmt: skip
        f.chmod(0o755)
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin", "OSTYPE": "darwin25"}
    said = {
        ("plist_lint", "/a b.plist"): "plutil LC_ALL=\n<-lint></a b.plist>",
        ("plist_raw", "/a b.plist", "KeepAlive"): "plutil LC_ALL=\n<-extract><KeepAlive><raw><-o><-></a b.plist>",
        ("file_mode", "/a b"): "stat LC_ALL=\n<-f><%Lp></a b>",
        ("file_time", "/a b", "%Y"): "date LC_ALL=\n<-r></a b><+%Y>",
        ("epoch_today_at", "1767000000", "4"): "date LC_ALL=\n<-j><-r><1767000000><-v4H><-v0M><-v0S><+%s>",
        ("epoch_of_start", "Mon Nov 24 12:00:00 2026"): "date LC_ALL=C\n<-j><-f><%a %b %e %T %Y><Mon Nov 24 12:00:00 2026><+%s>",
    }  # fmt: skip
    for args, want in said.items():
        r = call(*args, env=env)
        assert (r.stdout, r.returncode) == (want, 7), (
            args
        )  # its output and its exit status, untouched


# ------------------------------------------------------------------------------------------------ and it stays so
LINUX_BESIDE = re.compile(
    r"\bdate -d\b|\bmd5sum\b|\bstat -c\b"
)  # a script copied out of the repo has no lib.sh: it says both forms
MAC_FORM = re.compile(r"\bplutil -|\bstat -f\b|\bdate -(j|r|v)\b|\bsed -i ''|\bmd5 -")


def folder_is_copied(p: Path) -> bool:
    return p.is_relative_to(
        ROOT / "scripts/overnight"
    )  # installed into the overnight-session skill


@pytest.mark.guard
def test_no_script_calls_a_macos_form_past_the_helpers():
    found = [
        f"{p.relative_to(ROOT)}:{n}: {line.strip()}"
        for folder in ("scripts", "integrations/launchd")
        for p in sorted((ROOT / folder).rglob("*"))
        if p.is_file() and p != LIB and p.suffix in (".sh", "")
        for n, line in enumerate(p.read_text(errors="replace").splitlines(), 1)
        if MAC_FORM.search(line.split("#")[0])
        and not (folder_is_copied(p) and LINUX_BESIDE.search(line))
    ]
    assert found == [], "use the helper in integrations/launchd/lib.sh"


@pytest.mark.guard
def test_every_ps_that_reads_command_lines_asks_for_the_whole_line():
    """Without -ww `ps` cuts to $COLUMNS when that is in its environment, and a process whose name comes later is not found."""
    cut = []
    folders = ("brain", "foundry", "hub", "hub_channel", "hub_node", "hub_teams", "hubkit", "integrations", "ops", "scripts", "workers")  # fmt: skip
    for p in sorted(f for d in folders for f in (ROOT / d).rglob("*.py")):
        for node in ast.walk(ast.parse(p.read_text())):
            words = [e.value for e in getattr(node, "elts", []) if isinstance(e, ast.Constant) and isinstance(e.value, str)]  # fmt: skip
            if not words or words[0] not in ("ps", "/bin/ps"):
                continue
            if any(w.endswith(("command=", "args=")) for w in words) and not any(
                re.match(r"-\w*ww", w) for w in words
            ):
                cut.append(f"{p.relative_to(ROOT)}:{getattr(node, 'lineno', 0)}")
    assert cut == []


def test_a_long_command_line_is_read_whole_with_a_narrow_terminal_in_the_environment(monkeypatch):
    monkeypatch.setenv("COLUMNS", "80")
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)", "x" * 300, "THE-END"]
    )
    try:
        end = time.time() + 10
        while time.time() < end and "THE-END" not in dict(launcher.list_processes() or []).get(
            child.pid, ""
        ):
            time.sleep(0.05)
        assert dict(launcher.list_processes() or [])[child.pid].endswith("THE-END")
        assert standdown._ps(child.pid)[1].endswith("THE-END")  # noqa: SLF001
        assert next(p.cmd for p in health.processes() if p.pid == child.pid).endswith("THE-END")
    finally:
        child.kill()
        child.wait()


@pytest.mark.parametrize("where", [None, "/elsewhere/lsof"])
def test_lsof_is_looked_up_where_macos_does_not_have_it(monkeypatch, where):
    from foundry.ship import worktrees

    ran: list[str] = []

    def run(argv, **_):
        ran.append(argv[0])
        return subprocess.CompletedProcess(argv, 0, "p1\nn/x\n", "")

    monkeypatch.setattr(worktrees.subprocess, "run", run)
    monkeypatch.setattr(worktrees.shutil, "which", lambda _: where)
    monkeypatch.setattr(worktrees.Path, "exists", lambda _: False)
    assert worktrees.busy_paths() == ({"/x"} if where else None)  # None: nothing is removed
    assert ran == ([where] if where else [])
    monkeypatch.setattr(worktrees.Path, "exists", lambda p: str(p) == "/usr/sbin/lsof")
    assert worktrees.busy_paths() == {"/x"} and ran[-1] == "/usr/sbin/lsof"  # macOS: as it was


def test_without_the_helpers_the_stale_code_check_fails_and_does_not_say_all_is_well(tmp_path):
    """A copy of the script alone: an empty list would tell a deploy that there is nothing to restart."""
    script = tmp_path / "scripts" / "stale-code.sh"
    script.parent.mkdir()
    script.write_bytes((ROOT / "scripts" / "stale-code.sh").read_bytes())
    for args in ([], ["list"]):
        r = subprocess.run(["bash", str(script), *args], capture_output=True, text=True, timeout=60)
        assert r.returncode == 1 and "CANNOT TELL" in r.stderr
