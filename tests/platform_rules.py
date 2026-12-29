"""What a run on another system than the Mini may leave out, and that it always says so (docs/runbooks/tests-on-linux.md).

Two rules, both visible at the end of every run:

* `@pytest.mark.macos` marks a test that proves macOS itself (libproc, `ps -E`, sips). Elsewhere it is not run, and the summary
  names it: it never looks like a pass, nor like a skip that something on this machine caused.
* A skip that is not declared in `allowed_skips.txt` means that this machine lacks something the suite needs (Docker, a browser, jq).
  The summary names it; with HUB_TESTS_STRICT=1 the run also fails, so that a green strict run means that every test was run.

`ordinary_permissions` is for a test that takes a permission away and expects a failure: root ignores permission bits.
"""

from __future__ import annotations

import ctypes
import os
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

ALLOWED = Path(__file__).with_name("allowed_skips.txt")
LEFT_OUT: set[str] = set()  # the macos tests this run did not run, by test id


# ------------------------------------------------------------------------------------------------ the macos marker
@pytest.hookimpl(
    trylast=True
)  # after -m and -k: only what this run was asked for counts as left out
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if sys.platform == "darwin":
        return
    out = [i for i in items if i.get_closest_marker("macos")]
    if not out:
        return
    items[:] = [i for i in items if not i.get_closest_marker("macos")]
    config.hook.pytest_deselected(items=out)
    LEFT_OUT.update(i.nodeid for i in out)
    if hasattr(config, "workeroutput"):  # an xdist worker: only its controller prints
        config.workeroutput["macos_left_out"] = sorted(LEFT_OUT)  # type: ignore[attr-defined]


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node, error) -> None:
    LEFT_OUT.update(getattr(node, "workeroutput", {}).get("macos_left_out", []))


# ------------------------------------------------------------------------------------------------ skips
def allowed_skips(text: str) -> list[str]:
    """The test ids (or a whole file, or an id without its [parameters]) of `allowed_skips.txt`; every line must give a reason."""
    found = []
    for line in text.splitlines():
        entry, _, reason = line.partition("  # ")
        if not entry.strip() or line.startswith("#"):
            continue
        if not reason.strip():
            raise pytest.UsageError(f"{ALLOWED.name}: no reason after `  # ` for {entry.strip()}")
        found.append(entry.strip())
    return found


def undeclared(skipped: list[str], allowed: list[str]) -> list[str]:
    def declared(nodeid: str) -> bool:
        return any(nodeid == a or nodeid.startswith((f"{a}::", f"{a}[")) for a in allowed)

    return sorted({s for s in skipped if not declared(s)})


def _undeclared_of(config: pytest.Config) -> list[str]:
    reporter = config.pluginmanager.get_plugin("terminalreporter")
    skipped = [r.nodeid for r in reporter.stats.get("skipped", [])] if reporter else []
    return undeclared(skipped, allowed_skips(ALLOWED.read_text())) if skipped else []


def strict() -> bool:
    return os.environ.get("HUB_TESTS_STRICT") == "1"


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    if hasattr(session.config, "workeroutput"):
        return
    if strict() and exitstatus == pytest.ExitCode.OK and _undeclared_of(session.config):
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_terminal_summary(terminalreporter, exitstatus: int, config: pytest.Config) -> None:
    say = terminalreporter.write_line
    if LEFT_OUT:
        say(f"macOS only, NOT run on {sys.platform} ({len(LEFT_OUT)}): run these on the Mini")
        for nodeid in sorted(LEFT_OUT):
            say(f"  {nodeid}")
    if skips := _undeclared_of(config):
        what = "this run FAILS (HUB_TESTS_STRICT=1)" if strict() else "not every test was run"
        say(f"skipped and not in tests/{ALLOWED.name} ({len(skips)}): {what}")
        for nodeid in skips:
            say(f"  {nodeid}")


# ------------------------------------------------------------------------------------------------ permission bits
class _CapHeader(ctypes.Structure):
    _fields_ = [("version", ctypes.c_uint32), ("pid", ctypes.c_int)]


class _CapData(ctypes.Structure):
    _fields_ = [(n, ctypes.c_uint32) for n in ("effective", "permitted", "inheritable")]


OVERRIDE = (1 << 1) | (
    1 << 2
)  # CAP_DAC_OVERRIDE, CAP_DAC_READ_SEARCH: what lets root past permission bits


@pytest.fixture
def ordinary_permissions() -> Iterator[None]:
    """Permission bits count in this test, also when the suite runs as root (a cloud container): on Linux the two root powers over
    them are laid down for the test's own thread and taken up again. For what the test does itself, not for a program it starts."""
    if os.geteuid() != 0:
        yield
        return
    if sys.platform != "linux":
        pytest.fail("root ignores permission bits: run this test as an ordinary user")
    libc = ctypes.CDLL(None, use_errno=True)
    header, data = _CapHeader(0x20080522, 0), (_CapData * 2)()

    def call(name: str) -> None:
        if getattr(libc, name)(ctypes.byref(header), data) != 0:
            pytest.fail(
                f"root ignores permission bits and {name} failed ({os.strerror(ctypes.get_errno())}):"
                " run this test as an ordinary user (docs/runbooks/tests-on-linux.md)"
            )

    call("capget")
    before = data[0].effective
    data[0].effective = before & ~OVERRIDE
    call("capset")
    try:
        yield
    finally:
        data[0].effective = before
        call("capset")
