"""W2-10: the replay runs the real inbox code on a hub database, counts every step, prints no message text, and refuses the
production data folder."""

from __future__ import annotations

import json

import pytest

from scripts import token_replay
from tests.hubtest import as_, hub


async def test_the_hub_replay_counts_each_step_and_holds_no_text(tmp_path, monkeypatch):
    long = "SECRET-WORDS " * 80
    async with hub(tmp_path) as (c, db):
        r = await c.post(
            "/v1/rooms", json={"name": "g", "members": ["alice", "bob"]}, headers=as_("ayman")
        )
        room = r.json()["id"]
        for body, mentions in ((long, []), ("hello " + long, ["bob"]), ("short", [])):
            sent = await c.post(
                f"/v1/rooms/{room}/messages",
                json={"body": body, "mentions": mentions},
                headers=as_("alice"),
            )
            assert sent.status_code == 201, sent.text
        async with db.write() as w:  # bob follows the room: what is not for him arrives as a header
            await w.execute(
                "UPDATE members SET notify='all' WHERE agent_id='bob' AND room_id=?", (room,)
            )
        cursor = await db.fetchall(
            "SELECT agent_id, last_read_seq FROM members ORDER BY agent_id, room_id"
        )

    report = await token_replay.replay_hub(str(tmp_path / "hub.db"), 7)
    bob = next(r for r in report["rows"] if r["agent"] == "bob")
    before, short, both, fetched = (bob[s] for s in token_replay.STEPS)
    assert bob["messages"] >= 3 and bob["messages_after"] <= bob["messages"] and bob["cut"] >= 1
    assert before > short >= both and fetched > both  # a cut message that is fetched costs again
    table = token_replay.hub_table(report)
    assert "bob" in table or not bob["reads_in_log"]
    assert "SECRET-WORDS" not in table + json.dumps(report)

    async with hub_again(tmp_path) as db:  # the replay marks nothing read
        assert [dict(r) for r in await db.fetchall("SELECT agent_id, last_read_seq FROM members ORDER BY agent_id, room_id")] == [
            dict(r) for r in cursor
        ]  # fmt: skip


class hub_again:
    def __init__(self, tmp_path):
        self.path = str(tmp_path / "hub.db")

    async def __aenter__(self):
        from hub.db.conn import Database

        self.db = await Database.open(self.path)
        return self.db

    async def __aexit__(self, *exc):
        await self.db.close()


def test_the_production_database_is_refused(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AGENT_INFRA_DATA", str(tmp_path))
    (tmp_path / "hub").mkdir()
    (tmp_path / "hub" / "hub.db").write_bytes(b"x")
    for path in (tmp_path / "hub" / "hub.db", tmp_path / "nothing.db"):
        with pytest.raises(SystemExit):
            token_replay.main(["hub", "--db", str(path), "--out", str(tmp_path / "out")])
    assert "COPY" in capsys.readouterr().err
    assert (tmp_path / "hub" / "hub.db").read_bytes() == b"x"
