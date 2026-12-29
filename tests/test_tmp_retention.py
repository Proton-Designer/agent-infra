"""TEST-DISK: a passing test leaves no tmp_path behind, a failing one keeps its folder (the setting in pyproject.toml)."""

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_only_a_failed_test_keeps_its_folder(tmp_path):
    shutil.copy(ROOT / "pyproject.toml", tmp_path)
    (tmp_path / "test_two.py").write_text(
        "def test_passes(tmp_path):\n    (tmp_path / 'f').write_text('x')\n\n"
        "def test_fails(tmp_path):\n    (tmp_path / 'f').write_text('x')\n    raise AssertionError\n"
    )
    base = tmp_path / "base"
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "test_two.py", "-q", "-p", "no:cacheprovider", f"--basetemp={base}"],
        cwd=tmp_path, capture_output=True, text=True, timeout=60,
    )  # fmt: skip
    assert "1 failed, 1 passed" in done.stdout, done.stdout + done.stderr
    kept = sorted(p.name for p in base.iterdir() if p.is_dir() and not p.is_symlink())
    assert kept == ["test_fails0"]
