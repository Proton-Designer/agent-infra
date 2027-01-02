"""The full-disk fault takes room only on the drill's mounted image, and writes never more than it may."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.breakit import guard, rows, rows_files


def test_nothing_is_written_where_no_disk_is_mounted(tmp_path: Path) -> None:
    with pytest.raises(guard.Refused):
        rows_files.fill(tmp_path, 5)
    assert list(tmp_path.iterdir()) == []


def test_the_writing_stops_at_the_given_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a disk that never gets full: what is set aside is refused here, as on a full one."""
    monkeypatch.setattr(rows_files.os.path, "ismount", lambda path: True)

    def full(fd: int, size: int) -> None:
        raise OSError("no space")

    monkeypatch.setattr(rows_files, "_set_aside", full)
    rows_files.fill(tmp_path, 3)
    assert (tmp_path / "ballast").stat().st_size == 0
    assert (tmp_path / "ballast-written").stat().st_size == 3 << 20


def test_no_more_is_set_aside_than_the_small_disk_has(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Were it ever a larger disk, which never says no."""
    monkeypatch.setattr(rows_files.os.path, "ismount", lambda path: True)
    taken: list[int] = []
    monkeypatch.setattr(rows_files, "_set_aside", lambda fd, size: taken.append(size))
    rows_files.fill(tmp_path, 1)
    assert rows_files.DISK_MB << 20 <= sum(taken) < (rows_files.DISK_MB + 64) << 20


def test_the_row_waits_when_the_mini_itself_is_short(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rows_files, "real_free", lambda at: 14 << 30)
    monkeypatch.setattr(rows_files, "_attach", lambda *a: pytest.fail("a disk was made"))
    with pytest.raises(guard.Refused, match="15 GB"):
        rows_files._disk_full(SimpleNamespace(root=tmp_path), rows.Result("disk-full", "", ""))  # type: ignore[arg-type]
