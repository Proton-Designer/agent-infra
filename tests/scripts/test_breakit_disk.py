"""The full-disk fault writes only on the drill's mounted image, and never more than its size."""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.breakit import guard, rows_files


def test_nothing_is_written_where_no_disk_is_mounted(tmp_path: Path) -> None:
    with pytest.raises(guard.Refused):
        rows_files.fill(tmp_path, 5)
    assert list(tmp_path.iterdir()) == []


def test_the_filling_stops_at_the_given_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rows_files.os.path, "ismount", lambda path: True)
    rows_files.fill(tmp_path, 3)
    assert (tmp_path / "ballast").stat().st_size == 3 << 20
