"""START-CHAIN I10 and I11: the versions under the services are noted, a change is said, and an incident after it names it."""

from __future__ import annotations

import os
from datetime import UTC, datetime

import pytest

from hub.machines.incidents import wanted
from ops import incidents, versions
from ops.__main__ import main as ops_main
from tests.ops.test_ops import secret
from tests.scripts.test_dod_check import load


def installed(tmp_path, **tools: str):
    """A brew folder and a claude link as they are on the machine: links that end in the version."""
    brew = tmp_path / "opt"
    brew.mkdir(exist_ok=True)
    for tool, version in tools.items():
        real = tmp_path / "Cellar" / tool / version
        real.mkdir(parents=True, exist_ok=True)
        link = (tmp_path / ".local" / "bin" / "claude") if tool == "claude" else brew / tool
        link.parent.mkdir(parents=True, exist_ok=True)
        if (
            tool == "claude"
        ):  # as on the Mac: the version is itself a link, into an app bundle's file named `claude`
            file = tmp_path / "bundles" / version / "claude"
            file.parent.mkdir(parents=True, exist_ok=True)
            file.touch()
            real.rmdir()
            real.symlink_to(file)
        link.unlink(missing_ok=True)
        link.symlink_to(real)
    return str(brew)


def test_versions_are_read_off_the_links_and_a_change_is_kept(tmp_path):
    brew = installed(tmp_path, tmux="3.5a", uv="0.9.1", claude="2.1.3")
    run = str(tmp_path / "run")
    first = versions.current(str(tmp_path), brew)
    assert first["tmux"] == "3.5a" and first["claude"] == "2.1.3" and "neo4j" not in first
    versions.note(run, first, now=1000.0)
    assert versions.changed(run, now=1000.0) == []  # nothing to compare the first look with
    installed(tmp_path, claude="2.1.4")
    (tmp_path / "opt" / "tmux").unlink()
    versions.note(run, versions.current(str(tmp_path), brew), now=2000.0)
    got = [versions.words(c) for c in versions.changed(run, now=2000.0)]
    assert got == ["claude 2.1.3 to 2.1.4", "tmux 3.5a to gone"]
    assert versions.changed(run, now=2000.0 + versions.DAY_S + 1) == []
    assert os.stat(tmp_path / "run" / "versions.json").st_mode & 0o777 == 0o600


@pytest.mark.parametrize("text", ["", "not json", '{"changes": [{"at": "x"}]}', "[1]"])
def test_a_damaged_file_never_stops_an_incident_from_being_written(tmp_path, text):
    (tmp_path / "versions.json").write_text(text)
    line = incidents.add(str(tmp_path), "hub:keeper", "w", "d", True, "keeper")
    assert "changed" not in line


def test_an_incident_in_the_day_after_a_change_names_it_and_so_does_its_card(tmp_path):
    run = str(tmp_path)
    versions.note(run, {"claude": "2.1.3"})
    assert "changed" not in incidents.add(run, "hub:keeper", "w", "d", True, "keeper")
    versions.note(run, {"claude": "2.1.4"})
    lines = [incidents.add(run, "hub:keeper", "w", "term", True, "keeper") for _ in range(3)]
    assert lines[0]["changed"] == ["claude 2.1.3 to 2.1.4"]
    (want,) = wanted(lines, [], {}, datetime.now(UTC))
    assert "(within a day of an update: claude 2.1.3 to 2.1.4)" in want.body


@pytest.mark.parametrize("switch, said", [("", "practice"), ("HUB_WAKE_ON_UPDATE=on\n", "on")])
def test_ops_versions_says_what_changed_and_whether_the_wake_drill_runs(
    tmp_path, monkeypatch, capsys, switch, said
):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AGENT_INFRA_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("VERSIONS_BREW", installed(tmp_path, claude="2.1.3"))
    secret(tmp_path / "data" / "prod.env", switch)
    assert ops_main(["versions"]) == 0 and capsys.readouterr().out == ""
    installed(tmp_path, claude="2.1.4")
    assert ops_main(["versions"]) == 0
    assert capsys.readouterr().out == f"UPDATED claude\nWAKE-DRILL {said}\n"


def test_the_summary_line_says_which_were_updated_and_never_counts_it():
    post = load("selftest_post", "selftest_post.py")
    results = "dod-check PASS\nUPDATED claude\nUPDATED tmux\n"
    assert post.parse_results(results) == [("dod-check", True)]
    text = post.compose(post.parse_results(results), updated=post.parse_updated(results))
    assert "PASS (1/1)" in text and text.endswith("· updated: claude tmux")
