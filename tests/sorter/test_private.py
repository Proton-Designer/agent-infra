"""A marker word of the messages is in no table, log line, exception, argument, environment or file left behind: through the
whole turn with the real ClaudeSorter and a made-up `claude`, also when everything goes wrong."""

from __future__ import annotations

import json
import logging
import tempfile
from datetime import timedelta
from pathlib import Path

import pytest

from hub.sorter.session import ClaudeSorter
from tests.sorter.conftest import MIN, House, answer
from tests.sorter.test_session import Fake, failed, ok

WORD = "ZEBRAQUARTZ"


def everything_stored(folder: Path) -> bytes:
    return b"".join(p.read_bytes() for p in folder.glob("hub.db*"))


@pytest.mark.parametrize(
    "body",
    [
        ok([answer("c1")]),
        ok([answer("c1", summary=f"x {WORD} " * 3, why="y", verdict="bogus")]),
        failed(f"something went wrong with {WORD}"),
        f"sys.stderr.write({WORD!r}); sys.exit(2)",
        f"print({WORD!r})",
        "print(given)",
        "time.sleep(30)",
    ],
    ids=["ok", "bad", "error", "stderr", "garbage", "echo", "hang"],
)
async def test_no_word_of_a_message_stays(house: House, tmp_path, monkeypatch, caplog, body: str):
    caplog.set_level(logging.DEBUG)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    fake = Fake(tmp_path)
    fake.make(body)
    house.sorting.make_sorter = lambda account: ClaudeSorter(str(fake.path), account, timeout_s=1)
    text = f"Hello, the secret is {WORD} and nothing else."
    await house.arrive("m1", text=text, title=f"about {WORD}")
    await house.turn(6 * MIN)
    for _ in range(4):
        await house.turn(timedelta(minutes=31))
    calls = fake.calls()
    assert calls and any(WORD in c["stdin"] for c in calls)
    for c in calls:
        assert WORD not in json.dumps([c["argv"], c["env"], c["cwd"]])
    assert WORD.encode() not in everything_stored(tmp_path)
    assert WORD not in caplog.text
    assert list(scratch.iterdir()) == []


@pytest.mark.parametrize("point", ["fetch", "land", "done"])
async def test_nor_when_a_part_raises_with_the_words(house: House, tmp_path, caplog, point: str):
    caplog.set_level(logging.DEBUG)

    async def boom(*a, **kw):
        raise RuntimeError(f"failed on {WORD}")

    target = {"fetch": house.sources, "land": house.projects, "done": house.queue}[point]
    setattr(target, point, boom)
    await house.arrive("m1", text=f"the {WORD}")
    await house.turn(6 * MIN)
    await house.turn(31 * MIN)
    assert WORD not in caplog.text
    assert WORD.encode() not in everything_stored(tmp_path)


def test_the_repr_of_what_a_session_is_given_holds_no_words():
    from tests.sorter.test_check import batch

    assert WORD not in repr(batch(f"{WORD} {WORD}"))
