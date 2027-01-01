"""The drill supervisor keeps member tokens as private files and has the launch script read them from there."""

from __future__ import annotations

import subprocess
from pathlib import Path

from scripts.breakit import supervise


def test_tokens_are_private_files_and_a_missing_one_is_none(tmp_path: Path) -> None:
    store = supervise.Files(tmp_path / "tokens")
    assert store.get("a-1") is None
    store.set("a-1", "t0k")
    assert store.get("a-1") == "t0k"
    assert (tmp_path / "tokens" / "a-1").stat().st_mode & 0o777 == 0o600
    store.delete("a-1")
    store.delete("a-1")
    assert store.get("a-1") is None


def test_the_launch_line_reads_the_file(tmp_path: Path) -> None:
    supervise.Files(tmp_path / "with space").set("a-1", "t0k")
    line = f"cat '{tmp_path / 'with space'}'/a-1"
    assert (
        subprocess.run(["bash", "-c", line], capture_output=True, text=True, check=True).stdout
        == "t0k"
    )
