"""After a restart of the Mac: the list of what came back (ops/keeper_boot.py), through the keeper's own runs."""

from __future__ import annotations

import json
import os

import pytest

from ops import keeper_run as kr
from ops.keeper_table import TABLE
from tests.ops.test_keeper_run import GONE, SILENT, Rig


class Mac(Rig):
    """A Mac whose start number and age the test sets; every job of the table is installed and loaded."""

    def __init__(self, tmp, monkeypatch) -> None:
        super().__init__(tmp, monkeypatch)
        self.agents, self.loaded = tmp / "agents", tmp / "state" / "loaded"
        self.loaded.mkdir(parents=True, exist_ok=True)
        self.boot, self.up_since = "boot-1", self.now - 36 * 86400
        monkeypatch.setattr(kr.supervise, "boot_session", lambda: self.boot)
        monkeypatch.setattr(kr.eyes, "boot_age", lambda now: max(0.0, now - self.up_since))
        for s in TABLE:
            self.job(s.label)
        self.job("com.agent-infra.selftest")

    def job(self, label: str, loaded: bool = True) -> None:
        (self.agents / f"{label}.plist").write_text("x")
        (self.loaded / label).touch()
        if not loaded:
            (self.loaded / label).unlink()

    def restart(self, first_look: float = 40) -> None:
        self.boot, self.up_since = self.boot + "x", self.now - first_look

    def list(self) -> dict:
        return json.loads((self.run_dir / "boot.json").read_text())

    def told(self) -> str:
        p = self.run_dir / "say" / "keeper-restart.txt"
        return p.read_text() if p.exists() else ""

    def kept(self) -> list[dict]:
        p = self.run_dir / "boots.jsonl"
        return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


@pytest.fixture
def mac(tmp_path, monkeypatch) -> Mac:
    return Mac(tmp_path, monkeypatch)


def test_the_restart_before_the_first_look_is_no_news(mac, capsys):
    mac.is_ = {"hub": SILENT}
    mac.run(20)
    assert mac.told() == "" and mac.kept() == [] and mac.list()["done"]
    assert kr.main(["report"]) == 0
    assert "nobody noted what came back" in capsys.readouterr().out


def test_everything_back_is_one_line_with_the_times_and_no_word_to_him(mac, capsys):
    mac.run(2)
    mac.restart()
    mac.is_ = {"brain-mcp": SILENT, "neo4j": SILENT}
    mac.run()
    mac.is_ = {"brain-mcp": SILENT}
    mac.run()
    assert not mac.list()["done"]
    mac.is_ = {}
    mac.run(3)
    [line] = mac.kept()
    assert line["well"] == {s.name: 40 for s in TABLE} | {"neo4j": 100, "brain-mcp": 160}
    assert line["missing"] == [] and mac.told() == ""
    assert kr.main(["report"]) == 0
    assert "brain-mcp 160 s; missing: nothing" in capsys.readouterr().out


def test_what_is_missing_after_fifteen_minutes_is_told_once_and_taken_back(mac):
    mac.run()
    mac.restart(
        first_look=3 * 3600
    )  # somebody signed in three hours later: the time runs from then
    mac.is_ = {"hub-node": GONE}
    mac.job("com.agent-infra.selftest", loaded=False)
    mac.run(15)
    assert mac.told() == "" and mac.kept() == []
    mac.run()
    told = mac.told()
    assert "The program that wakes agents, the job selftest." in told and "restarted at" in told
    assert [x["missing"] for x in mac.kept()] == [["hub-node", "selftest"]]
    mac.is_ = {}
    mac.run()
    assert "the job selftest." in mac.told() and "wakes agents" not in mac.told()
    mac.job("com.agent-infra.selftest")
    mac.run(2)
    assert mac.told() == "" and len(mac.kept()) == 1
    mac.is_ = {"hub": SILENT}  # later trouble has nothing to do with the restart
    mac.run(3)
    assert mac.told() == ""


def test_a_sleep_inside_the_fifteen_minutes_does_not_count(mac):
    mac.run()
    mac.restart()
    mac.is_ = {"brain-mcp": SILENT}
    mac.run(5)
    mac.now += 2 * 3600  # the lid, or a keeper that was away
    mac.run(2)
    assert mac.told() == "" and not mac.list()["done"]  # slow to wake is not "did not come back"
    mac.run(12)
    assert "The Brain." in mac.told()


def test_switched_off_on_purpose_or_not_installed_is_not_missing(mac):
    mac.run()
    mac.restart()
    (mac.agents / "sh.brew.ollama.plist").unlink()
    mac.is_ = {"ollama": kr.eyes.Answer(loaded=False, installed=False), "librarian": GONE}
    for label in ("com.agent-infra.librarian", "com.agent-infra.selftest"):
        mac.job(label, loaded=False)
        kr.offnote.write(label, "by hand", mac.now + 3600, os.getpid())
    mac.run()
    assert mac.list()["done"] and mac.list()["missing"] == []


def test_a_list_that_cannot_be_made_costs_no_run(mac, monkeypatch, capsys):
    def broken(*args):
        raise RuntimeError

    mac.run()
    mac.restart()
    monkeypatch.setattr(kr.keeper_boot, "look", broken)
    mac.run()
    assert "the list after a restart: RuntimeError" in capsys.readouterr().err
    assert (mac.run_dir / "beats" / "keeper.json").exists()


def test_the_sign_of_life_comes_before_the_list(mac, monkeypatch):
    mac.run()
    mac.restart()
    beat = mac.run_dir / "beats" / "keeper.json"
    beat.unlink()
    there = []
    monkeypatch.setattr(kr, "after_a_restart", lambda *args: there.append(beat.exists()))
    assert kr.main([]) == 0
    assert there == [True]


def test_a_mac_that_does_not_say_which_start_it_is_gets_no_list(mac):
    mac.boot = ""
    mac.run(2)
    assert not (mac.run_dir / "boot.json").exists()
