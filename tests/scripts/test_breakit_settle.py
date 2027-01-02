"""Between two rows of a drill the copy forgets what the row before did, so that its starts are not counted against the next."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from scripts.breakit import rows


def test_no_start_record_of_an_earlier_row_is_left(tmp_path: Path) -> None:
    run = tmp_path / "data" / "run"
    run.mkdir(parents=True)
    (tmp_path / "state").mkdir()
    for name in ("hub", "brain-mcp", "brain-indexer"):  # whoever `ops run` starts leaves one
        (run / f"{name}.starts").write_text("1\n")
    (run / "keeper.json").write_text("{}")
    c = SimpleNamespace(
        root=tmp_path, data=tmp_path / "data", loaded=lambda _: True, ready=lambda: True,
        note_family=lambda _: None, alarms=SimpleNamespace(refusing=True, got=["old"]),
    )  # fmt: skip
    rows.settle(c)  # type: ignore[arg-type]
    assert not list(run.glob("*.starts"))
    assert (run / "keeper.json").exists() and c.alarms.got == []
