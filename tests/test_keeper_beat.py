from __future__ import annotations

import os

from hub import keeper_beat


def test_an_old_sign_of_life_is_no_sign_and_none_at_all_is_no_keeper(tmp_path):
    db = tmp_path / "hub" / "hub.db"
    assert keeper_beat.runs(db, 10_000.0) is True
    beat = tmp_path / "run" / "beats" / "keeper.json"
    beat.parent.mkdir(parents=True)
    beat.write_text("{}")
    os.utime(beat, (9_000.0, 9_000.0))
    assert keeper_beat.runs(db, 9_599.0) is True and keeper_beat.runs(db, 9_601.0) is False
