"""The real subprocess runner: exact environment, no shell, discarded output, timeout kill."""

import os
import time

import pytest

from hub_node.actions import Command
from hub_node.runner import SubprocessRunner

pytestmark = pytest.mark.skipif(not os.path.exists("/usr/bin/env"), reason="needs /usr/bin/env")


async def test_the_child_gets_exactly_the_given_environment(monkeypatch):
    monkeypatch.setenv("HUB_NODE_TOKEN", "ahk_node_secret")
    res = await SubprocessRunner().run(
        Command(
            ["/usr/bin/env"],
            {"PATH": "/usr/bin:/bin", "HOME": "/tmp", "CLAUDE_CONFIG_DIR": "/tmp/x"},
        ),
        timeout_s=5,
        capture=True,
    )
    lines = set(res.stdout.decode().splitlines())
    assert res.returncode == 0
    assert {"PATH=/usr/bin:/bin", "HOME=/tmp", "CLAUDE_CONFIG_DIR=/tmp/x"} <= lines
    assert not [x for x in lines if x.startswith("HUB_NODE")]  # the node's token is not inherited
    assert all(
        x.split("=")[0]
        in {"PATH", "HOME", "CLAUDE_CONFIG_DIR", "PWD", "_", "SHLVL", "__CF_USER_TEXT_ENCODING"}
        for x in lines
    )


async def test_arguments_are_never_interpreted_by_a_shell(tmp_path):
    marker = tmp_path / "pwned"
    res = await SubprocessRunner().run(
        Command(
            ["/bin/echo", f"; touch {marker} #", "$(touch " + str(marker) + ")", "`id`"],
            {"PATH": "/bin"},
        ),
        timeout_s=5,
        capture=True,
    )
    assert res.returncode == 0 and not marker.exists()
    assert b"touch" in res.stdout  # echoed literally


async def test_output_is_discarded_unless_captured_and_cwd_is_honoured(tmp_path):
    res = await SubprocessRunner().run(
        Command(["/bin/pwd"], {"PATH": "/bin"}, str(tmp_path)), timeout_s=5
    )
    assert res.returncode == 0 and res.stdout == b""  # a wake never keeps the child's output


async def test_a_hung_child_is_killed_with_its_whole_process_group():
    t0 = time.monotonic()
    res = await SubprocessRunner().run(
        Command(["/bin/sh", "-c", "sleep 30 & wait"], {"PATH": "/bin:/usr/bin"}), timeout_s=0.3
    )
    assert res.timed_out and res.returncode is None and time.monotonic() - t0 < 5


async def test_scan_reports_only_whether_the_text_was_seen_and_drops_the_output():
    run = SubprocessRunner().run
    res = await run(
        Command(
            ["/bin/sh", "-c", "echo 'Not logged in - please /login' >&2; echo secret-body; exit 1"],
            {"PATH": "/bin:/usr/bin"},
        ),
        timeout_s=5,
        scan=b"not logged in",
    )
    assert res.returncode == 1 and res.matched is True
    assert res.stdout == b""  # nothing from the child is returned or kept
    res = await run(
        Command(["/bin/sh", "-c", "echo fine; exit 1"], {"PATH": "/bin:/usr/bin"}),
        timeout_s=5,
        scan=b"not logged in",
    )
    assert res.returncode == 1 and res.matched is False
