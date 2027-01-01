"""The files half of the backup (ops/files_copy.py)."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from ops import files_copy
from ops.__main__ import main as ops_main
from ops.paths import layout
from tests.ops import test_dbguard

live = test_dbguard.live  # a data folder with a database in it

NOON = datetime(2027, 1, 2, 12, 0)


@pytest.fixture
def lay(tmp_path):
    at = layout({"HOME": str(tmp_path), "AGENT_INFRA_DATA": str(tmp_path / "data dir")})
    (at.data / "hub" / "attachments" / "ab").mkdir(parents=True)
    (at.data / "hub" / "attachments" / "ab" / "photo").write_bytes(b"photo")
    at.prod_env.write_text("HUB_X=1\n")
    at.prod_env.chmod(0o600)
    at.secrets.mkdir()
    (at.secrets / "key").write_text("SECRET")
    at.agents.mkdir(parents=True)
    (at.agents / "com.agent-infra.hub.plist").write_text("ours")
    (at.agents / "com.other.plist").write_text("not ours")
    return at


def names(folder) -> set[str]:
    return {p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()}


def test_a_days_copy_holds_files_settings_and_plists_and_outlives_them(lay):
    assert "3 file(s)" in files_copy.take(lay, NOON)
    day = files_copy.folder(lay) / "2027-01-02"
    assert names(day) == {"attachments/ab/photo", "prod.env", "LaunchAgents/com.agent-infra.hub.plist"}  # fmt: skip
    assert (day / "prod.env").stat().st_mode & 0o777 == 0o600
    assert day.stat().st_mode & 0o777 == 0o700
    (lay.hub_db.parent / "attachments" / "ab" / "photo").unlink()
    lay.prod_env.write_text("")  # a mishap
    assert (day / "attachments/ab/photo").read_bytes() == b"photo"
    assert (day / "prod.env").read_text() == "HUB_X=1\n"
    assert "already" in files_copy.take(lay, NOON)  # the good copy of today is not replaced
    assert (day / "prod.env").read_text() == "HUB_X=1\n"


def test_fourteen_days_stay_and_nothing_that_is_not_ours_goes(lay, tmp_path):
    at = files_copy.folder(lay)
    at.mkdir(parents=True)
    (at / "notes").mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "x").write_text("x")
    (at / "2026-01-01").symlink_to(elsewhere)
    for i in range(20):
        files_copy.take(lay, NOON + timedelta(days=i))
    left = sorted(p.name for p in at.iterdir())
    assert [n for n in left if n.startswith("2027")] == [
        f"{NOON + timedelta(days=i):%Y-%m-%d}" for i in range(6, 20)
    ]
    assert "notes" in left and "2026-01-01" in left and (elsewhere / "x").exists()


def test_the_half_copy_of_a_killed_run_goes_with_the_next(lay):
    half = files_copy.folder(lay) / ".2026-12-31.partial"
    half.mkdir(parents=True)
    (half / "x").write_text("x")
    files_copy.take(lay, NOON)
    assert [p.name for p in files_copy.folder(lay).iterdir()] == ["2027-01-02"]


def test_a_copy_that_fails_leaves_no_half_day_and_the_older_ones(lay, monkeypatch):
    files_copy.take(lay, NOON)
    real = files_copy._clone

    def full(src, to) -> None:
        if src.name == "prod.env":
            raise OSError("no space")
        real(src, to)

    monkeypatch.setattr(files_copy, "_clone", full)
    with pytest.raises(OSError):
        files_copy.take(lay, NOON + timedelta(days=1))
    assert [p.name for p in files_copy.folder(lay).iterdir()] == ["2027-01-02"]


def test_only_the_nightly_job_copies_files_and_their_failure_is_no_failed_database_backup(
    live, monkeypatch, capsys
):
    assert ops_main(["backup"]) == 0  # a deploy's own
    assert not (live.data / "backups" / "files").exists()
    assert ops_main(["backup", "--files"]) == 0
    assert len(files_copy.days(live.data / "backups" / "files")) == 1

    def broken(*args):
        raise OSError("x")

    monkeypatch.setattr(files_copy, "take", broken)
    assert ops_main(["backup", "--files"]) == 1
    assert "files: not copied" in capsys.readouterr().err
    assert not (live.data / "run" / "backup-fails.json").exists()
