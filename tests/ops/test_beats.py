"""Signs of life (ops/beats.py) and how the keeper reads them: nothing is written by a program that did not say it is the real one,
and a sign is judged only when the process that runs now wrote it."""

from __future__ import annotations

import json
import os
import types
from pathlib import Path

import pytest

from ops import beats
from ops import keeper_look as kl
from ops.keeper import Answer, World, decide
from ops.keeper_table import TABLE

ROWS = {s.name: s for s in TABLE}


@pytest.fixture
def data(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("AGENT_INFRA_DATA", str(tmp_path))
    monkeypatch.delenv("TEAMS_STATE_DIR", raising=False)
    monkeypatch.setattr(beats, "_mine", {})
    return tmp_path


def clock(monkeypatch, start: float = 1000.0) -> list[float]:
    """A clock of the sign's own: patching `time.monotonic` itself would stop asyncio."""
    now = [start]
    monkeypatch.setattr(beats, "time", types.SimpleNamespace(monotonic=lambda: now[0], time=lambda: 5.0))  # fmt: skip
    return now


def test_without_a_start_nothing_is_written(data):
    beats.beat("hub-node", "link")
    assert not (data / "run").exists()


def test_every_part_is_there_from_the_start_and_a_beat_is_written_at_most_every_ten_seconds(data, monkeypatch):  # fmt: skip
    now = clock(monkeypatch)
    beats.start("team-supervisor", ["main", "disk"])
    got = beats.read("team-supervisor")
    assert got["parts"] == {"main": 1000.0, "disk": 1000.0} and got["pid"] == os.getpid() and got["boot"]  # fmt: skip
    now[0] = 1005.0
    beats.beat("team-supervisor", "main")
    assert beats.read("team-supervisor")["parts"]["main"] == 1000.0
    now[0] = 1011.0
    beats.beat("team-supervisor", "disk")
    assert beats.read("team-supervisor")["parts"] == {"main": 1005.0, "disk": 1011.0}
    assert oct((data / "run" / "beats" / "team-supervisor.json").stat().st_mode & 0o777) == "0o600"


def test_a_copy_with_its_own_state_and_no_data_folder_writes_nothing_live(data, monkeypatch):
    monkeypatch.delenv("AGENT_INFRA_DATA")
    monkeypatch.setenv("HOME", str(data))
    monkeypatch.setenv("TEAMS_STATE_DIR", str(data / "state"))
    beats.start("team-supervisor", ["main"])
    assert beats.main(["librarian", "ensure", "--pid", "5"]) == 0
    assert not (data / "Library").exists()


def test_a_test_run_that_names_no_data_folder_writes_nothing(data, monkeypatch):
    monkeypatch.delenv("AGENT_INFRA_DATA")
    monkeypatch.setenv("HOME", str(data))
    beats.start("brain-indexer", ["poll"])
    assert beats.main(["librarian", "ensure", "--pid", "5"]) == 0
    assert not (data / "Library").exists()


def test_the_indexers_own_environment_says_where_its_sign_goes(tmp_path):
    from ops.config import service_env
    from ops.paths import layout

    lay = layout({"AGENT_INFRA_DATA": str(tmp_path)})
    assert (
        service_env("brain-indexer", lay, {})["AGENT_INFRA_DATA"] == str(lay.data) == str(tmp_path)
    )


def test_a_folder_that_cannot_be_written_never_raises(data):
    (data / "run").write_text("a file where the folder belongs")
    beats.start("hub-node", ["link"])
    beats.beat("hub-node", "link")
    assert beats.main(["librarian", "ensure", "--pid", "5"]) == 0


def test_from_shell_the_sign_is_the_shells(data):
    assert beats.main(["librarian", "ensure", "--pid", "4321", "--start"]) == 0
    got = beats.read("librarian")
    assert got["pid"] == 4321 and list(got["parts"]) == ["ensure"]


def stamp(data: Path, name: str, age: float = 0.0, pid: int | None = None, boot: str | None = None) -> None:  # fmt: skip
    folder = data / "run" / "beats"
    folder.mkdir(parents=True, exist_ok=True)
    at = kl.time.monotonic() - age
    parts = {part: at for part, _ in ROWS[name].parts}
    doc = {"boot": boot or kl.supervise.boot_session(), "pid": pid or os.getpid(), "parts": parts}
    (folder / f"{name}.json").write_text(json.dumps(doc))


def test_a_part_that_is_silent_too_long_is_named(data):
    s = ROWS["hub-node"]
    assert kl.silent_part(s, os.getpid()) == ""  # no stamp: an older release, nothing to say
    stamp(data, "hub-node", age=10)
    assert kl.silent_part(s, os.getpid()) == ""
    stamp(data, "hub-node", age=10_000)
    assert kl.silent_part(s, os.getpid()) == "link"


def test_a_sign_of_another_process_or_another_boot_is_not_judged(data):
    s = ROWS["hub-node"]
    stamp(data, "hub-node", age=10_000, pid=os.getppid())  # written above the job, not by it
    assert kl.silent_part(s, os.getpid()) == ""
    stamp(data, "hub-node", age=10_000, boot="another")
    assert kl.silent_part(s, os.getpid()) == ""
    stamp(
        data, "hub-node", age=10_000
    )  # a child of the job counts: launchd starts `uv`, that starts Python
    assert kl.silent_part(s, os.getppid()) == "link"


def test_the_keeper_sees_a_silent_part_as_silence_and_says_which(data, monkeypatch):
    monkeypatch.setattr(kl, "job", lambda label: (True, os.getpid()))
    stamp(data, "hub-node", age=10_000)
    got = kl.look(ROWS["hub-node"], str(data))
    assert not got.ok and got.fault == "silent" and "`link`" in got.what
    stamp(data, "hub-node")
    assert kl.look(ROWS["hub-node"], str(data)).ok
    on = frozenset({"hub-node"})
    state = {"at": 1_000_000.0 - 60}
    for i in range(ROWS["hub-node"].silent_after):
        d = decide(TABLE, state, {"hub-node": Answer(pid=7, what="its part `link` has been silent too long")}, World(now=1_000_000.0 + 60 * i, on=on))  # fmt: skip
        state = d.state
    assert d.step and (d.step.service, d.step.do) == ("hub-node", "term")
    assert d.notes[-1]["what"] == "its part `link` has been silent too long"


def test_a_service_with_no_address_and_no_process_is_not_well(data, monkeypatch):
    monkeypatch.setattr(kl, "job", lambda label: (True, 0))  # loaded, and it dies at every start
    got = kl.look(ROWS["team-supervisor"], str(data))
    assert not got.ok and got.fault == "silent" and got.what == "it is loaded and has no process"
    monkeypatch.setattr(kl, "job", lambda label: (True, os.getpid()))
    assert kl.look(ROWS["team-supervisor"], str(data)).ok


@pytest.mark.guard
def test_every_service_of_the_table_has_an_address_entry():
    assert {s.name for s in TABLE} == set(kl.ASK)
    assert all(s.parts for s in TABLE if not kl.ASK[s.name])
