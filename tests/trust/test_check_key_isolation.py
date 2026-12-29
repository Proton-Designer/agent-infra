"""The check runs as a real other user where the tests may switch users (root), and on closed folders everywhere."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check_key_isolation.py"
PYTHON = shutil.which("python3", path="/usr/bin:/opt/homebrew/bin:/usr/local/bin") or "python3"
FILES = ("hub/hub.db", "hub/hub.db-wal", "hub/hub.db-shm", "backups/hub/hub-20270210T031500Z.db")


@pytest.fixture
def data() -> Iterator[Path]:
    """As the hub leaves it: folders 0700, files 0600. Not in tmp_path: another user could not get there at all."""
    top = Path(tempfile.mkdtemp())
    top.chmod(0o755)
    shutil.copy(SCRIPT, top / "check.py")
    (top / "check.py").chmod(0o644)
    root = top / "data"
    root.mkdir(0o755)
    root.chmod(0o755)
    for name in FILES:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("SECRET-WORDS")
        (root / name).chmod(0o600)
    yield root
    for d, inside, _ in os.walk(top):  # a closed folder is opened before the walk goes into it
        for name in inside:
            os.chmod(Path(d) / name, 0o700)
    shutil.rmtree(top)


def run(data: Path, script: Path | None = None) -> tuple[int, str]:
    r = subprocess.run(
        [PYTHON, str(script or data.parent / "check.py"), "--data", str(data)],
        capture_output=True,
        text=True,
        check=False,
        cwd="/",
        **({"user": 65534, "group": 65534, "extra_groups": []} if os.geteuid() == 0 else {}),
    )
    assert "SECRET-WORDS" not in r.stdout + r.stderr and not r.stderr
    return r.returncode, r.stdout


def close(*paths: Path) -> None:
    for p in paths:
        p.chmod(0o000)


def test_isolated(data):
    close(data / "hub", data / "backups/hub")
    code, out = run(data)
    assert code == 0 and "isolated" in out and out.count("closed: ") == 5


@pytest.mark.parametrize("name", FILES)
def test_one_readable_file_is_enough_to_fail(data, name):
    for f in FILES:
        (data / f).chmod(0o000)
    for folder in ("hub", "backups", "backups/hub"):
        (data / folder).chmod(0o755)
    assert run(data)[0] == 0
    (data / name).chmod(0o644)
    code, out = run(data)
    assert code == 1 and f"CAN BE READ: {data / name}" in out and out.count("CAN BE READ") == 1


def test_a_database_put_aside_counts(data):
    for f in FILES:
        (data / f).chmod(0o000)
    for folder in ("hub", "backups", "backups/hub"):
        (data / folder).chmod(0o755)
    aside = data / "hub/hub.db.bad"
    aside.write_text("x")
    aside.chmod(0o644)
    assert run(data)[0] == 1


def test_a_folder_that_can_be_entered_but_not_listed_is_not_called_isolated(data):
    for f in FILES:
        (data / f).chmod(0o000)
    close(data / "hub")
    (data / "backups").chmod(0o755)
    (data / "backups/hub").chmod(0o111)
    assert run(data)[0] == 1


def test_nothing_there_proves_nothing(data):
    code, out = run(data / "elsewhere", data.parent / "check.py")
    assert code == 2 and "Nothing is proved" in out


def test_it_changes_nothing(data):
    before = {p: p.stat() for p in data.rglob("*")}
    run(data)
    after = {p: p.stat() for p in data.rglob("*")}
    assert {p: (s.st_mtime_ns, s.st_size, s.st_mode) for p, s in before.items()} == {
        p: (s.st_mtime_ns, s.st_size, s.st_mode) for p, s in after.items()
    }
