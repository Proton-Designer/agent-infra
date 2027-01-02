"""The keeper mends a broken .venv of the deploy folder (ops/venv_repair.py): only a broken one, one try, never beside a deploy."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

from ops import hold
from ops import venv_repair as vr

OK = {"hub": True, "brain-mcp": True, "brain-indexer": True}
DOWN = {**OK, "hub": False}
NOW = 1_800_000_000.0
NOTHING_OFF: frozenset = frozenset()


class Deploy:
    """A release folder whose own "hub" and "brain" import what the test says."""

    def __init__(self, tmp: Path, monkeypatch) -> None:
        self.data, self.folder = tmp / "data", tmp / "data" / "deploy"
        self.run = self.data / "run"
        self.run.mkdir(parents=True)
        for name in ("hub/__init__", "hub/app", "brain/__init__", "brain/mcp/__init__",
                     "brain/mcp/__main__", "brain/cli"):  # fmt: skip
            path = self.folder / f"{name}.py"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("")
        (self.folder / "uv.lock").write_text("")
        self.python = self.folder / ".venv" / "bin" / "python"
        self.have_python()
        monkeypatch.delenv("AGENT_INFRA_DEPLOY", raising=False)

    def have_python(self) -> None:
        self.python.parent.mkdir(parents=True, exist_ok=True)
        self.python.symlink_to(sys.executable)

    def hub_imports(self, line: str) -> None:
        (self.folder / "hub" / "app.py").write_text(line + "\n")

    def plan(self, mode="on", ok=DOWN, off=NOTHING_OFF, now=NOW) -> str:
        return vr.plan(mode, str(self.data), str(self.run), dict(ok), off, now)

    def incidents(self) -> list[dict]:
        path = self.run / "incidents.jsonl"
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def said(self) -> str:
        path = self.run / "say" / "keeper-venv.txt"
        return path.read_text() if path.exists() else ""


@pytest.fixture
def deploy(tmp_path, monkeypatch):
    return Deploy(tmp_path, monkeypatch)


def test_a_sound_folder_is_never_touched(deploy):
    assert deploy.plan(ok=DOWN) == "" and deploy.plan(ok=OK) == ""
    assert deploy.incidents() == [] and not (deploy.run / "venv.json").exists()


def test_no_python_is_broken_even_while_every_service_still_answers(deploy):
    deploy.python.unlink()
    assert deploy.plan(ok=OK) == "run"


def test_a_link_that_points_nowhere_is_no_python(deploy):
    deploy.python.unlink()
    deploy.python.symlink_to(deploy.folder / "nothing-here")
    assert deploy.plan(ok=OK) == "run"


def _no_start(deploy: Deploy, body: bytes) -> None:
    deploy.python.unlink()
    deploy.python.write_bytes(body)
    deploy.python.chmod(0o755)


@pytest.mark.parametrize(
    "body",
    [b"#!/bin/sh\nexit 1\n", b"#!/bin/sh\nkill -ABRT $$\n", b"\x00\x01 not a program"],
    ids=["fails", "dies by a signal", "no program"],
)
def test_a_python_that_is_there_but_does_not_start_is_broken(deploy, body):
    _no_start(deploy, body)
    assert deploy.plan(ok=OK) == ""  # nothing is wrong yet, so it is not started
    assert deploy.plan(ok=DOWN) == "run"
    assert vr.read(str(deploy.run / "venv.json"))["why"] == vr.NO_START


def test_a_python_too_slow_to_tell_is_left_alone_and_the_sentence_stays(deploy, monkeypatch):
    _no_start(deploy, b"#!/bin/sh\nexec sleep 30\n")
    vr.say(str(deploy.run), "broken")
    real = vr.broken
    monkeypatch.setattr(vr, "broken", lambda d, r, imports: real(d, r, imports, wait=1))
    assert deploy.plan(ok=DOWN) == "" and deploy.said() == "broken\n"
    assert not (deploy.run / "venv.json").exists()


def test_a_missing_package_counts_once_a_service_is_not_well(deploy):
    deploy.hub_imports("import a_package_that_is_not_there")
    assert deploy.plan(ok=OK) == ""  # nothing is wrong yet, so nothing is tried out
    assert deploy.plan(ok=DOWN) == "run"


@pytest.mark.parametrize(
    "line",
    ["import hub.nothing_here", "raise SyntaxError('ours')", "raise RuntimeError('settings')"],
)
def test_a_fault_of_the_release_is_not_the_folders(deploy, line):
    deploy.hub_imports(line)
    assert deploy.plan() == ""


def test_nothing_to_do_without_a_release_folder_or_with_everything_off(deploy):
    deploy.python.unlink()
    assert deploy.plan(off=frozenset(OK)) == ""
    assert deploy.plan(ok={}) == ""
    assert deploy.plan(mode="off") == ""
    (deploy.folder / "uv.lock").unlink()
    assert deploy.plan() == ""


def test_practice_writes_one_line_and_the_switch_turned_on_still_gets_a_try(deploy):
    deploy.python.unlink()
    assert deploy.plan(mode="practice") == "" and deploy.plan(mode="practice", now=NOW + 60) == ""
    assert [(x["key"], x["did"], x["held"]) for x in deploy.incidents()] == [
        ("venv:keeper", "would run uv sync", None)
    ]
    assert deploy.plan(mode="on", now=NOW + 120) == "run"


def test_one_try_a_day_and_release(deploy):
    deploy.python.unlink()
    assert deploy.plan() == "run"
    assert deploy.plan(now=NOW + 60) == "" and deploy.plan(mode="practice", now=NOW + 90) == ""
    assert deploy.plan(now=NOW + 86400) == "run"
    (deploy.run / "deploy.json").write_text(json.dumps({"to": "abc", "at": "later"}))
    assert deploy.plan(now=NOW + 86460) == "run"


def test_a_folder_broken_again_after_the_days_try_is_told_once(deploy, tmp_path, monkeypatch):
    deploy.python.unlink()
    _uv(tmp_path, deploy, monkeypatch)
    assert deploy.plan() == "run" and _try(deploy) == 0 and deploy.said() == ""
    deploy.python.unlink()
    assert deploy.plan(now=NOW + 300) == "" and "broken again" in deploy.said()
    os.unlink(deploy.run / "say" / "keeper-venv.txt")
    assert deploy.plan(now=NOW + 360) == "" and deploy.said() == ""


def test_the_sentence_is_taken_back_when_somebody_mended_it(deploy):
    vr.write(str(deploy.run / "venv.json"), {"at": NOW, "told": True})
    vr.say(str(deploy.run), "broken")
    assert deploy.plan(ok=OK) == "" and deploy.said() == ""


@pytest.mark.parametrize("memory", [None, {}, {"at": NOW, "told": False}])
def test_an_old_sentence_goes_whatever_the_memory_says(deploy, memory):
    """The memory can lose "told": a try that found the deploy lock taken writes {}, a new try starts at False."""
    if memory is not None:
        vr.write(str(deploy.run / "venv.json"), memory)
    vr.say(str(deploy.run), "broken")
    assert deploy.plan(ok=OK) == "" and deploy.said() == ""


def test_all_syncs_of_the_one_try_share_one_limit(deploy, tmp_path, monkeypatch):
    deploy.python.unlink()
    log, uv = tmp_path / "uv.log", tmp_path / "uv"
    uv.write_text(f'#!/bin/sh\necho "$*" >>"{log}"\nexec sleep 30\n')
    uv.chmod(0o755)
    monkeypatch.setenv("AGENT_INFRA_UV", str(uv))
    monkeypatch.setattr(vr, "SYNC_S", 2)
    assert deploy.plan() == "run"
    t0 = time.monotonic()
    assert _try(deploy) == 1 and time.monotonic() - t0 < 10
    assert len(log.read_text().splitlines()) == 1  # no time left for a second one
    assert "did not finish" in deploy.said() and not hold.held(str(deploy.data))


def _uv(tmp: Path, deploy: Deploy, monkeypatch, mends_with: str = "--offline") -> Path:
    """A `uv` that notes its arguments and mends the folder when they hold `mends_with` ("" = never)."""
    log, uv = tmp / "uv.log", tmp / "uv"
    mend = f'mkdir -p "{deploy.python.parent}"; ln -sf "{sys.executable}" "{deploy.python}"'
    test = f'case "$*" in *{mends_with}*) {mend}; : >"{deploy.folder}/hub/app.py" ;; esac; exit 0'
    uv.write_text(f'#!/bin/sh\necho "$*" >>"{log}"\n{test if mends_with else "exit 2"}\n')
    uv.chmod(0o755)
    monkeypatch.setenv("AGENT_INFRA_UV", str(uv))
    return log


def _try(deploy: Deploy) -> int:
    return vr.work(str(deploy.data), str(deploy.folder))


def test_the_try_syncs_as_a_deploy_does_without_the_network_first(deploy, tmp_path, monkeypatch):
    deploy.python.unlink()
    log = _uv(tmp_path, deploy, monkeypatch)
    assert deploy.plan() == "run" and _try(deploy) == 0
    assert log.read_text().splitlines() == [
        f"sync --frozen --no-dev --project {deploy.folder} --offline"
    ]
    assert deploy.incidents()[-1]["held"] is True and deploy.said() == ""
    assert not hold.held(str(deploy.data))  # the deploy lock is free again


def test_a_half_there_package_gets_every_package_put_in_again(deploy, tmp_path, monkeypatch):
    deploy.hub_imports("import a_package_that_is_not_there")
    log = _uv(tmp_path, deploy, monkeypatch, mends_with="--reinstall")
    assert deploy.plan() == "run" and _try(deploy) == 0
    assert [x.split()[-1] for x in log.read_text().splitlines()] == [
        "--offline",
        str(deploy.folder),
        "--reinstall",
    ]


@pytest.mark.parametrize("missing", [False, True])
def test_a_try_that_fails_is_told(deploy, tmp_path, monkeypatch, missing):
    deploy.python.unlink()
    _uv(tmp_path, deploy, monkeypatch, mends_with="")
    if missing:
        monkeypatch.setenv("AGENT_INFRA_UV", str(tmp_path / "no-uv-here"))
    assert deploy.plan() == "run" and _try(deploy) == 1
    assert ("uv is not on this Mac" if missing else "no network?") in deploy.said()
    assert deploy.incidents()[-1]["held"] is False
    assert vr.read(str(deploy.run / "venv.json"))["told"] and not os.path.exists(deploy.python)


def _stand_in(tmp: Path, monkeypatch, body: str) -> None:
    uv = tmp / "uv"
    uv.write_text(f"#!/bin/sh\n{body}\n")
    uv.chmod(0o755)
    monkeypatch.setenv("AGENT_INFRA_UV", str(uv))


def test_a_python_uv_cannot_mend_is_said_as_that_and_not_as_the_network(
    deploy, tmp_path, monkeypatch
):
    _no_start(deploy, b"#!/bin/sh\nexit 1\n")
    _stand_in(
        tmp_path, monkeypatch, "exit 2"
    )  # as the real uv does: it cannot ask that Python anything
    assert deploy.plan() == "run" and _try(deploy) == 1
    assert (
        "does not start and uv cannot mend" in deploy.said() and "move .venv aside" in deploy.said()
    )
    assert "network?" not in deploy.said()


def test_what_the_release_itself_lacks_is_named_and_not_blamed_on_the_network(
    deploy, tmp_path, monkeypatch
):
    deploy.hub_imports("import a_package_that_is_not_there")
    _stand_in(tmp_path, monkeypatch, "exit 0")  # every sync goes through and the import still fails
    assert deploy.plan() == "run" and _try(deploy) == 1
    assert "(a_package_that_is_not_there)" in deploy.said() and "the release" in deploy.said()
    assert "network?" not in deploy.said()


def test_a_reinstall_that_fails_is_not_the_releases_fault(deploy, tmp_path, monkeypatch):
    """A half-there package with no cache and no network: the first two syncs find nothing amiss, only --reinstall fails."""
    deploy.hub_imports("import a_package_that_is_not_there")
    _stand_in(tmp_path, monkeypatch, 'case "$*" in *--reinstall*) exit 2 ;; esac; exit 0')
    assert deploy.plan() == "run" and _try(deploy) == 1
    assert "could not put the packages in again (no network?)" in deploy.said()
    assert "--no-dev --reinstall`" in deploy.said()  # a plain sync would do nothing
    assert "the release" not in deploy.said()


def test_no_sync_beside_a_deploy(deploy, tmp_path, monkeypatch):
    deploy.python.unlink()
    log = _uv(tmp_path, deploy, monkeypatch)
    assert deploy.plan() == "run"
    fd = hold.take(str(deploy.data))
    assert fd is not None
    try:
        assert _try(deploy) == 0
    finally:
        os.close(fd)
    assert not log.exists() and not os.path.exists(deploy.python)
    assert deploy.plan(now=NOW + 60) == "run"  # that was no try


def test_the_try_runs_as_a_program_of_its_own(deploy, tmp_path, monkeypatch):
    """What the keeper starts: `python -I -S venv_repair.py <data> <deploy>`, outside its own process group."""
    deploy.python.unlink()
    log = _uv(tmp_path, deploy, monkeypatch)
    assert deploy.plan() == "run"
    vr.start(str(deploy.data))
    end = time.monotonic() + 30
    while time.monotonic() < end and not (deploy.incidents() or [{}])[-1].get("held"):
        time.sleep(0.1)
    assert deploy.incidents()[-1]["did"] == "ran uv sync" and log.exists()
