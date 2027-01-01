"""RM-7: Pause stops every action at once and survives the hub being away; an action is real only while both leads switched it
on for the code that is running. Everything here works on folders the test makes."""

from __future__ import annotations

import json
import shutil
import time
import types
from pathlib import Path
from typing import Any

import pytest

from hub_teams import supervisor
from hub_teams.api import ApiError
from hub_teams.resources import __main__ as program
from hub_teams.resources import control
from scripts import resources_clean as clean
from tests.hub_teams.test_resources import reading
from tests.hub_teams.test_resources_clean import GIB, Rig, rig  # noqa: F401

LEADS = ("lead", "agent-hub-2-lead-1")
ISO = "2027-01-01T12:00:00.000Z"


@pytest.fixture(autouse=True)
def _own_settings(monkeypatch):
    monkeypatch.delenv("RESOURCES_SWITCH_APPROVERS", raising=False)
    monkeypatch.delenv("AGENT_TEAM_AGENT", raising=False)


def two_finished(rig: Rig) -> list[Path]:  # noqa: F811
    return [rig.wt("done1"), rig.wt("done2")]


def test_no_file_is_running_and_a_file_that_cannot_be_read_is_paused(tmp_path):
    assert control.pause_state(tmp_path) == {"paused": False, "at": None, "by": ""}
    for text in (
        "not json",
        '{"paused": "yes"}',
        '{"paused": 0}',
        '{"paused": ""}',
        '{"paused": null}',
        "[]",
        "",
    ):
        (tmp_path / control.PAUSE).write_text(text)
        assert control.paused(tmp_path), text
    (tmp_path / control.PAUSE).unlink()
    (tmp_path / control.PAUSE).mkdir()  # there, and not a file one can read
    assert control.pause_state(tmp_path)["by"] == "an unreadable pause file"


def test_a_folder_pass_under_way_stops_before_its_next_folder(rig, monkeypatch):  # noqa: F811
    made = two_finished(rig)
    real = clean.worktrees.remove

    def remove_then_somebody_pauses(repo, wt):
        why = real(repo, wt)
        control.set_pause(rig.state, True, "ayman")
        return why

    monkeypatch.setattr(clean.worktrees, "remove", remove_then_somebody_pauses)
    report = rig.run(folders="on")
    assert sorted(p.exists() for p in made) == [False, True]
    assert [k["why"] for k in report["kept"]] == ["paused"] and report["paused"] is True


def test_a_cache_pass_under_way_stops_before_its_next_cache(rig, monkeypatch):  # noqa: F811
    made = [rig.wt(n, ahead=True, venv=True) for n in ("a1", "a2", "a3")]
    real = shutil.rmtree

    def remove_then_somebody_pauses(path, **kw):
        real(path, **kw)
        control.set_pause(rig.state, True, "ayman")

    def free() -> int:  # each removal pays, so only the pause can end the pass
        return 10 * GIB + GIB * sum(not (p / ".venv").exists() for p in made)

    monkeypatch.setattr(clean.shutil, "rmtree", remove_then_somebody_pauses)
    report = rig.run(free=free, caches="on")
    assert sum((p / ".venv").is_dir() for p in made) == 2
    assert [k["why"] for k in report["kept"]] == ["paused"]


def test_a_pause_during_the_look_stops_the_trim(rig):  # noqa: F811
    (rig.home / clean.COLIMA_DISK).parent.mkdir(parents=True)
    (rig.home / clean.COLIMA_DISK).write_bytes(b"x" * 100_000)
    rig.free = 10 * GIB
    real = rig.command

    def pause_while_it_measures(args):
        if "df" in args:
            control.set_pause(rig.state, True, "ayman")
        return real(args)

    rig.command = pause_while_it_measures
    rig.run(trim="on")
    assert not any("fstrim" in a for a in rig.ran)


def test_paused_nothing_is_done_and_the_watching_goes_on(rig):  # noqa: F811
    made = two_finished(rig)
    control.set_pause(rig.state, True, "ayman")
    report = rig.run(folders="on")
    assert all(p.is_dir() for p in made) and report["modes"]["folders"] == "practice"
    assert report["paused"] is True and len(report["would_or_did"]["folders"]) == 2
    control.set_pause(rig.state, False, "ayman")
    rig.run(folders="on")
    assert not any(p.is_dir() for p in made)


def test_an_unreadable_pause_file_stops_the_pass(rig):  # noqa: F811
    made = two_finished(rig)
    (rig.state / control.PAUSE).write_text("{broken")
    rig.run(folders="on")
    assert all(p.is_dir() for p in made)


def test_with_the_hub_down_the_command_pauses_and_the_pass_obeys(rig, monkeypatch, capsys):  # noqa: F811
    made = two_finished(rig)
    monkeypatch.setenv("TEAMS_STATE_DIR", str(rig.state))
    monkeypatch.setenv("AGENT_TEAM_AGENT", "lead")

    def down(host):
        raise ApiError(503, "unreachable")

    sup: Any = types.SimpleNamespace(api=types.SimpleNamespace(pause_order=down), host="mini", reg=types.SimpleNamespace(base=rig.state))  # fmt: skip
    with pytest.raises(ApiError):  # its thread says so and goes on; the file is not touched
        supervisor.TeamSupervisor.apply_pause_order(sup)
    assert control.main(["pause"]) == 0
    assert control.pause_state(rig.state)["by"] == "lead"
    rig.run(folders="on")
    assert all(p.is_dir() for p in made)
    assert control.main(["resume"]) == 0 and not control.paused(rig.state)
    assert control.main(["status"]) == 0 and '"paused": false' in capsys.readouterr().out


def order(paused: bool, at: float) -> dict:
    return {"paused": paused, "at": control._iso(at), "by": "Ayman, on the console"}


def test_the_later_of_button_and_command_wins(tmp_path):
    now = time.time()
    assert control.apply_order(tmp_path, order(True, now - 100), now) and control.paused(tmp_path)
    assert control.pause_state(tmp_path)["by"] == "Ayman, on the console"
    assert not control.apply_order(tmp_path, order(True, now - 100), now), "taken once"
    control.set_pause(tmp_path, False, "lead", now - 50)
    assert not control.apply_order(tmp_path, order(True, now - 100), now), "an older order"
    assert not control.paused(tmp_path)
    assert control.apply_order(tmp_path, order(True, now - 10), now) and control.paused(tmp_path)
    for junk in (None, {}, {"paused": "no", "at": ISO}, {"paused": False, "at": "never"}):
        assert not control.apply_order(tmp_path, junk, now) and control.paused(tmp_path)


def test_an_old_resume_never_wakes_a_manager_with_a_broken_file(tmp_path):
    now = time.time()
    (tmp_path / control.PAUSE).write_text("{broken")
    assert not control.apply_order(tmp_path, order(False, now - 3600), now)
    assert control.paused(tmp_path)
    assert control.apply_order(tmp_path, order(False, now - 5), now) and not control.paused(
        tmp_path
    )
    (tmp_path / control.PAUSE).write_text("{broken")
    assert control.apply_order(tmp_path, order(True, now - 3600), now), "a pause is always taken"


def test_an_action_is_on_only_when_both_leads_switched_it_on(tmp_path):
    ok, said = control.switch(tmp_path, "trim", LEADS[0], True)
    assert ok and "still in practice" in said and not control.switched_on(tmp_path, "trim")
    for who in ("local command", "agent-hub-2-engineer-1", "ayman"):
        assert not control.switch(tmp_path, "trim", who, True)[0]
    assert not control.switched_on(tmp_path, "trim")
    ok, said = control.switch(tmp_path, "trim", LEADS[1], True)
    assert ok and "ON" in said and control.switched_on(tmp_path, "trim")
    assert not control.switched_on(tmp_path, "folders")
    record = control.switches(tmp_path)["trim"]["record"]
    assert set(record["by"]) == set(LEADS) and record["fingerprint"] == control.fingerprint("trim")
    history = [json.loads(x) for x in (tmp_path / control.HISTORY).read_text().splitlines()]
    assert [(h["what"], h["by"]) for h in history] == [("on", LEADS[0]), ("on", LEADS[1])]
    assert all(h["fingerprint"] and h["at"] for h in history)
    assert control.switch(tmp_path, "trim", LEADS[0], False)[0]
    assert not control.switched_on(tmp_path, "trim")
    assert not control.switch(tmp_path, "nonsense", LEADS[0], True)[0]
    (tmp_path / control.SWITCHES).write_text("{broken")
    assert not any(v["on"] for v in control.switches(tmp_path).values())


def checkout(tmp_path: Path) -> Path:
    root = tmp_path / "code"
    for name in {n for files in control.FILES.values() for n in files}:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(control.ROOT / name, root / name)
    return root


def on_kinds(state: Path, root: Path) -> list[str]:
    return [k for k in control.FILES if control.switched_on(state, k, root)]


def test_a_changed_file_sends_only_the_kinds_that_use_it_back_to_practice(tmp_path):
    root, state = checkout(tmp_path), tmp_path / "state"
    assert all(control.fingerprint(k) for k in control.FILES), "every listed file is there"
    for kind in control.FILES:
        for who in LEADS:
            control.switch(state, kind, who, True, root)
    assert on_kinds(state, root) == ["trim", "folders", "caches"]
    with (root / "foundry/ship/worktrees.py").open("a") as f:
        f.write("# a new rule\n")
    assert on_kinds(state, root) == ["trim"]
    control.switch(
        state, "folders", LEADS[0], True, root
    )  # one lead is not enough for the new code
    assert on_kinds(state, root) == ["trim"]
    control.switch(state, "folders", LEADS[1], True, root)
    assert on_kinds(state, root) == ["trim", "folders"]
    (root / "scripts/disk_sweep.py").unlink()
    assert on_kinds(state, root) == []


def test_the_environment_can_only_hold_an_action_back(rig):  # noqa: F811
    made = two_finished(rig)
    for who in LEADS:
        control.switch(rig.state, "folders", who, True)

    def mode(**env: str) -> str:
        return clean.Cleaner(rig.state, rig.home, [rig.repo], {f"RESOURCES_CLEAN_{k.upper()}": v for k, v in env.items()},
                             command=rig.command, busy=rig.busy, free=lambda: rig.free).modes["folders"]  # fmt: skip

    assert (mode(), mode(folders="on"), mode(folders="practice"), mode(folders="of"), mode(folders="off")) == (
        "on", "on", "practice", "practice", "off")  # fmt: skip
    control.switch(rig.state, "folders", LEADS[0], False)
    assert (mode(), mode(folders="on")) == ("practice", "practice")
    assert all(p.is_dir() for p in made)


def test_the_report_says_the_pause_and_what_is_on(tmp_path):
    for who in LEADS:
        control.switch(tmp_path, "trim", who, True)
    control.set_pause(tmp_path, True, "lead")
    watch = program.Watch(
        tmp_path, "mini", run=lambda args: "", read=lambda at: reading(at), home=tmp_path
    )
    doc = watch.tick()[1]
    assert (doc["pause"]["paused"], doc["pause"]["by"], doc["on"]) == (True, "lead", ["trim"])
