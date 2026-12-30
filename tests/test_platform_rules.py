"""What a run leaves out is always said (tests/platform_rules.py): each case is a small pytest run of its own."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests import platform_rules

ROOT = Path(__file__).resolve().parents[1]
CONFTEST = """
import sys
from pathlib import Path
from tests import platform_rules
from tests.platform_rules import pytest_collection_modifyitems, pytest_sessionfinish, pytest_terminal_summary, pytest_testnodedown
platform_rules.ALLOWED = Path(__file__).with_name("allowed.txt")
sys.platform = {platform!r}
"""
TESTS = """
import pytest

@pytest.mark.macos
def test_mac(): pass

def test_plain(): pass

@pytest.mark.parametrize("n", [1, 2])
def test_known(n): pytest.skip("declared")

@pytest.mark.skipif({lacks}, reason="no such tool here")
def test_tool(): pass
"""
MARKER = "[pytest]\nmarkers =\n    macos: x\n"


def run(
    tmp: Path, *args: str, platform: str = "linux", lacks: bool = False, strict: bool = False,
    allowed: str = "test_it.py::test_known  # a known gap\n",
) -> subprocess.CompletedProcess[str]:  # fmt: skip
    (tmp / "conftest.py").write_text(CONFTEST.format(platform=platform))
    (tmp / "test_it.py").write_text(TESTS.format(lacks=lacks))
    (tmp / "pytest.ini").write_text(MARKER)
    (tmp / "allowed.txt").write_text(allowed)
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    env |= {"PYTHONPATH": str(ROOT), "HUB_TESTS_STRICT": "1" if strict else ""}
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *args],
        cwd=tmp, env=env, capture_output=True, text=True, timeout=120,
    )  # fmt: skip


@pytest.mark.parametrize("workers", [(), ("-n", "2")])
def test_a_macos_test_is_not_run_elsewhere_and_is_named(tmp_path, workers):
    r = run(tmp_path, *workers, strict=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "macOS only, NOT run on linux (1)" in r.stdout and "test_it.py::test_mac" in r.stdout
    assert "2 passed, 2 skipped" in r.stdout and "not in tests/" not in r.stdout


def test_a_macos_test_this_run_was_not_asked_for_is_not_named(tmp_path):
    r = run(tmp_path, "-k", "plain")
    assert r.returncode == 0 and "1 passed" in r.stdout and "macOS only" not in r.stdout


def test_on_macos_it_runs_and_nothing_is_said(tmp_path):
    r = run(tmp_path, platform="darwin", strict=True)
    assert r.returncode == 0 and "3 passed" in r.stdout and "macOS only" not in r.stdout


@pytest.mark.parametrize("workers", [(), ("-n", "2")])
def test_an_undeclared_skip_is_named_and_fails_only_a_strict_run(tmp_path, workers):
    r = run(tmp_path, *workers, lacks=True)
    assert r.returncode == 0 and "not every test was run" in r.stdout
    assert "test_it.py::test_tool" in r.stdout and "test_it.py::test_known" not in r.stdout
    r = run(tmp_path, *workers, lacks=True, strict=True)
    assert r.returncode == 1 and "this run FAILS" in r.stdout


def test_a_module_that_skips_itself_is_named_too(tmp_path):
    (tmp_path / "test_gone.py").write_text("import pytest\npytest.importorskip('no_such_module')\n")
    r = run(tmp_path, strict=True)
    assert r.returncode == 1 and "  test_gone.py" in r.stdout


def test_a_declaration_covers_a_test_its_parameters_or_a_file_and_nothing_beside_them():
    allowed = ["a.py", "b.py::test_x", "c.py::test_y[1]"]
    skipped = ["a.py::test_1", "a.py", "b.py::test_x[2]", "b.py::test_x", "c.py::test_y[1]"]
    assert platform_rules.undeclared(skipped, allowed) == []
    beside = ["a.pyx::test_1", "b.py::test_xy", "c.py::test_y[2]"]
    assert platform_rules.undeclared(beside, allowed) == beside


@pytest.mark.guard
def test_every_declared_skip_exists_and_has_a_reason():
    entries = platform_rules.allowed_skips(platform_rules.ALLOWED.read_text())
    for entry in entries:
        file, _, test = entry.partition("::")
        assert (ROOT / file).is_file(), entry
        assert not test or f"def {test.partition('[')[0]}(" in (ROOT / file).read_text(), entry
    with pytest.raises(pytest.UsageError):
        platform_rules.allowed_skips("tests/x.py::test_y\n")


def test_permission_bits_count_even_for_root(tmp_path, ordinary_permissions):
    folder = tmp_path / "ro"
    folder.mkdir()
    folder.chmod(0o500)
    try:
        with pytest.raises(PermissionError):
            (folder / "x").write_text("x")
    finally:
        folder.chmod(0o700)
    (folder / "x").write_text("x")
