"""One run of the keeper (ops/keeper_run.py): what it may do, what it leaves on disk, and that it stays away when it must."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from ops import hold, offnote
from ops import keeper_run as kr
from ops.keeper import Answer
from ops.keeper_table import TABLE
from tests.scripts import fake_launchctl

OK = Answer(ok=True, pid=100)
SILENT = Answer(pid=100)
GONE = Answer(loaded=False)
ME = f"gui/{os.getuid()}"


class Rig:
    def __init__(self, tmp: Path, monkeypatch) -> None:
        self.data, self.log, self.is_ = tmp / "data", tmp / "log", {}
        self.run_dir, self.now = self.data / "run", time.time()
        self.data.mkdir()
        fake_launchctl.install(tmp / "launchctl", tmp / "state", self.log)
        (tmp / "agents").mkdir()
        sysctl = tmp / "sysctl"
        sysctl.write_text("#!/bin/sh\necho '{ sec = 1000, usec = 5 } x'\n")
        sysctl.chmod(0o755)
        for name, value in {
            "AGENT_INFRA_DATA": self.data, "AGENTS_DIR": tmp / "agents", "LAUNCHCTL": tmp / "launchctl", "SYSCTL": sysctl,
            "TEAMS_STATE_DIR": tmp, "HUB_KEEPER_ON": "",
        }.items():  # fmt: skip
            monkeypatch.setenv(name, str(value))
        monkeypatch.delenv("AGENT_INFRA_OFF_DIR", raising=False)
        monkeypatch.setattr(kr.signal, "alarm", lambda s: None)
        monkeypatch.setattr(kr.eyes, "load_per_core", lambda: 0.5)
        monkeypatch.setattr(
            kr.eyes, "look_at_all", lambda table, agents: {s.name: OK for s in TABLE} | self.is_
        )
        monkeypatch.setattr(kr.time, "time", lambda: self.now)

    def run(self, looks=1) -> None:
        for _ in range(looks):
            assert kr.main([]) == 0
            self.now += 60

    def done(self) -> list[str]:
        """What launchctl was asked to change."""
        lines = self.log.read_text().splitlines() if self.log.exists() else []
        return [x.split(" ", 1)[1] for x in lines if not x.startswith("launchctl print")]

    def incidents(self) -> list[dict]:
        p = self.run_dir / "incidents.jsonl"
        return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []

    def memory(self) -> dict:
        return json.loads((self.run_dir / "keeper.json").read_text())


@pytest.fixture
def rig(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch)
    yield r


def test_practice_writes_one_line_and_touches_nothing(rig):
    rig.is_ = {"hub": SILENT, "brain-mcp": GONE}
    rig.run(20)
    assert rig.done() == []
    assert [(i["key"], i["did"], i["by"]) for i in rig.incidents()] == [
        ("brain-mcp:keeper", "would load it", "keeper"),
        ("hub:keeper", "would restart it", "keeper"),
    ]
    assert json.loads((rig.run_dir / "beats" / "keeper.json").read_text())["parts"]["run"] > 0
    assert not (rig.run_dir / "say").exists()
    assert (rig.run_dir / "keeper.json").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("where", ["environment", "prod.env"])
def test_a_service_that_is_named_is_repaired_and_no_other(rig, monkeypatch, where):
    if where == "environment":
        monkeypatch.setenv("HUB_KEEPER_ON", "brain-mcp, hub,nonsense")
    else:
        monkeypatch.delenv("HUB_KEEPER_ON")
        (rig.data / "prod.env").write_text('HUB_KEEPER_ON=""\nHUB_KEEPER_ON="brain-mcp,hub"\n')
    rig.is_ = {"hub": SILENT, "ollama": SILENT}
    rig.run(4)  # the first run only begins
    assert rig.done() == [f"kill SIGTERM {ME}/com.agent-infra.hub"]
    assert rig.memory()["services"]["hub"]["phase"] == "repairing"
    rig.is_ = {"ollama": SILENT}
    rig.run(12)
    assert len(rig.done()) == 1 and rig.incidents()[-1]["did"] == "would restart it"


def test_no_memory_no_step(rig, monkeypatch):
    monkeypatch.setenv("HUB_KEEPER_ON", "hub")
    rig.is_ = {"hub": SILENT}
    rig.run(3)
    monkeypatch.setattr(kr, "write", lambda *a: (_ for _ in ()).throw(OSError("no space left")))
    with pytest.raises(OSError):
        rig.run()
    assert rig.done() == []


def test_it_is_remembered_before_it_is_done(rig, monkeypatch):
    monkeypatch.setenv("HUB_KEEPER_ON", "hub")
    rig.is_ = {"hub": SILENT}
    rig.run(3)
    seen = []
    monkeypatch.setattr(
        kr.hands, "term", lambda label: seen.append(rig.memory()["services"]["hub"]["phase"]) or ""
    )
    rig.run()
    assert seen == ["repairing"]


def test_a_step_that_did_not_work_is_written_down(rig, monkeypatch):
    monkeypatch.setenv("HUB_KEEPER_ON", "hub")
    monkeypatch.setattr(kr.hands, "term", lambda label: "launchctl could not signal it (x)")
    rig.is_ = {"hub": SILENT}
    rig.run(4)
    assert (
        rig.incidents()[-1]["held"] is False and "could not signal" in rig.incidents()[-1]["what"]
    )


def test_a_kill_asks_once_more_whose_process_it_is(rig, monkeypatch):
    monkeypatch.setenv("HUB_KEEPER_ON", "hub")
    killed = []
    monkeypatch.setattr(kr.hands, "kill", lambda pid, record: killed.append(pid) or "")
    rig.is_ = {"hub": SILENT}
    monkeypatch.setattr(kr.eyes, "job", lambda label: (True, 555))
    rig.run(5)
    assert killed == [] and "another process" in rig.incidents()[-1]["what"]
    assert kr.act(kr.decide.__globals__["Step"]("hub", "kill", 555), str(rig.run_dir)) == ""
    assert killed == [555]


def test_a_loaded_job_without_a_process_is_started(rig, monkeypatch):
    monkeypatch.setenv("HUB_KEEPER_ON", "hub")
    rig.is_ = {"hub": Answer(pid=0)}
    rig.run(4)
    assert rig.done() == [f"kickstart {ME}/com.agent-infra.hub"]


def test_a_forgotten_service_is_loaded_and_one_with_a_note_is_left(rig, monkeypatch, tmp_path):
    monkeypatch.setenv("HUB_KEEPER_ON", "hub,brain-indexer")
    offnote.write("com.agent-infra.hub", "on purpose", None, os.getpid())
    rig.is_ = {"hub": GONE, "brain-indexer": GONE}
    rig.run(10)
    plist = tmp_path / "agents" / "com.agent-infra.brain-indexer.plist"
    assert rig.done()[0] == f"bootstrap {ME} {plist}"
    assert not any("com.agent-infra.hub" in x for x in rig.done())
    assert rig.memory()["services"]["hub"]["phase"] == "off"


def test_it_stays_away_during_a_deploy_a_restart_by_hand_and_a_pause(rig, monkeypatch, capsys):
    monkeypatch.setenv("HUB_KEEPER_ON", "hub")
    rig.is_ = {"hub": SILENT}
    rig.run()
    fd = hold.take(str(rig.data))
    assert fd is not None
    rig.run(6)
    os.close(fd)
    (rig.data / "restart.lock").write_text("")
    rig.run(6)
    (rig.data / "restart.lock").unlink()
    assert kr.main(["pause", "30m", "I", "am", "looking"]) == 0
    rig.run(30)
    assert rig.done() == []
    kr.main(["report"])
    assert "repairs" in capsys.readouterr().out
    rig.run(3)  # the pause has ended by itself
    assert len(rig.done()) == 1
    assert kr.main(["pause", "2h", "again"]) == 0 and kr.pause_until(str(rig.data), rig.now) > 0
    assert kr.main(["resume"]) == 0 and kr.pause_until(str(rig.data), rig.now) == 0


def test_the_mark_of_a_restart_counts_while_that_restart_lives(rig):
    mark = rig.data / "restart.lock"
    alive = subprocess.Popen(["/bin/sleep", "60"])
    now = rig.now

    def counts(text: str, made_ago: float = 0.0) -> bool:
        mark.write_text(text)
        os.utime(mark, (now - made_ago, now - made_ago))
        return kr.restarting(str(rig.data), now, kr.supervise.processes())

    try:
        assert counts(f"{alive.pid}\n", -2)
        assert not counts(
            f"{alive.pid}\n", 600
        )  # made before that process began: the number came round again
        assert counts("", 600) and not counts("", 3700)  # an older prod.sh names nobody: by age
        assert kr.restarting(str(rig.data), now, {}) is False
    finally:
        alive.kill()
        alive.wait()
    assert not counts(f"{alive.pid}\n", -2)  # killed: its mark says nothing any more
    mark.unlink()
    assert not kr.restarting(str(rig.data), now, {})


def test_a_service_left_off_by_a_deploy_that_was_killed_is_loaded_again(rig, monkeypatch):
    monkeypatch.setenv("HUB_KEEPER_ON", "hub")
    gone = subprocess.Popen(["/bin/sleep", "0"])
    gone.wait()
    (rig.data / "restart.lock").write_text(f"{gone.pid}\n")
    offnote.write("com.agent-infra.hub", "deploy", rig.now + 600, gone.pid)
    rig.is_ = {"hub": GONE}
    rig.run(3)
    assert any(x.startswith("bootstrap") for x in rig.done())


@pytest.mark.parametrize("args", [["pause"], ["pause", "2h"], ["pause", "25h", "x"], ["pause", "0m", "x"], ["pause", "2d", "x"], ["x"]])  # fmt: skip
def test_what_it_does_not_understand_it_does_not_do(rig, args):
    assert kr.main(args) == 2 and not (rig.run_dir / "keeper.pause").exists()


def test_given_up_leaves_one_sentence_and_takes_it_back(rig, monkeypatch):
    monkeypatch.setenv("HUB_KEEPER_ON", "hub")
    rig.is_ = {"hub": SILENT}
    rig.run(40)
    told = rig.run_dir / "say" / "keeper-hub.txt"
    assert told.read_text().startswith("The hub does not answer")
    rig.is_ = {}
    rig.run(35)
    assert not told.exists()


def test_a_heartbeat_that_hangs_is_ended_and_started_again_every_five_minutes(
    rig, monkeypatch, tmp_path
):
    hangs = subprocess.Popen(["/bin/sleep", "60"])
    beat_file = rig.data / "heartbeat" / "beat"
    rig.run(3)  # none here: nothing
    beat_file.parent.mkdir()
    beat_file.write_text("")
    os.utime(beat_file, (rig.now, rig.now))
    rig.run(5)
    assert rig.done() == []
    monkeypatch.setattr(kr.eyes, "job", lambda label: (True, hangs.pid))
    rig.run(2)
    assert hangs.wait(5) == -9
    assert rig.done() == [f"kickstart {ME}/com.agent-infra.heartbeat"]
    assert rig.incidents()[-1]["key"] == "heartbeat:keeper" and rig.incidents()[-1]["held"] is True
    monkeypatch.setattr(kr.eyes, "job", lambda label: (True, 0))
    rig.run(3)
    assert len(rig.done()) == 1
    rig.run(3)
    assert len(rig.done()) == 2
    monkeypatch.setattr(kr.eyes, "job", lambda label: (False, 0))  # taken out on purpose
    rig.run(12)
    assert len(rig.done()) == 2


def test_a_second_run_at_the_same_time_does_nothing(rig):
    import fcntl

    rig.run()
    before = rig.memory()
    with open(rig.run_dir / "keeper.lock") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        rig.run()
    assert rig.memory() == before


def test_check_and_report_write_nothing(rig, capsys):
    assert kr.main(["check"]) == 0 and kr.main(["report"]) == 0
    assert not rig.run_dir.exists()
    assert "can work" in capsys.readouterr().out


def test_the_real_program_with_nothing_but_the_standard_library(tmp_path):
    fake_launchctl.install(tmp_path / "launchctl", tmp_path / "state", tmp_path / "log")
    env = {
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(tmp_path), "LAUNCHCTL": str(tmp_path / "launchctl"),
        "AGENT_INFRA_DATA": str(tmp_path / "data"), "AGENTS_DIR": str(tmp_path),
    }  # fmt: skip
    for python in {sys.executable, "/usr/bin/python3"}:
        if os.path.exists(python):
            r = subprocess.run(
                [python, "-I", "-S", kr.__file__],
                env=env,
                capture_output=True,
                text=True,
                timeout=40,
            )
            assert r.returncode == 0, r.stderr
    assert json.loads((tmp_path / "data" / "run" / "keeper.json").read_text())["services"]["hub"]


@pytest.mark.guard
def test_it_is_written_for_the_oldest_python_it_may_meet():
    for name in ("keeper_run", "keeper_boot", "offnote", "hold", "supervise"):
        ast.parse(Path(kr.__file__).with_name(f"{name}.py").read_text(), feature_version=(3, 9))


def test_the_sentence_about_a_held_database_stays_while_it_is_held(rig, monkeypatch):
    monkeypatch.setenv("HUB_KEEPER_ON", "hub")
    rig.is_ = {"hub": Answer(ok=True, pid=100, tell="Another program holds the hub's database.")}
    rig.run(5)
    told = rig.run_dir / "say" / "keeper-hub.txt"
    assert told.read_text() == "Another program holds the hub's database.\n" and rig.done() == []
    rig.is_ = {}
    rig.run(1)
    assert not told.exists()


def test_a_repair_is_marked_for_the_start_that_follows(rig, monkeypatch):
    monkeypatch.setenv("HUB_KEEPER_ON", "hub")
    rig.is_ = {"hub": SILENT}
    rig.run(3)  # the first run only begins
    assert not (rig.run_dir / "hub.repair").exists() and rig.done() == []
    rig.run()
    assert (rig.run_dir / "hub.repair").exists() and len(rig.done()) == 1


def test_only_a_step_counts_as_something_that_happened_not_the_notes_about_it(rig, monkeypatch):
    from hub.machines.incidents import counted

    monkeypatch.setenv("HUB_KEEPER_ON", "hub")
    rig.is_ = {"hub": SILENT}
    rig.run(40)  # two restarts that do not help, then given up
    got = rig.incidents()
    assert len(got) > 3 and [x["did"] for x in got if counted(x)] == ["term", "term", "gave up"]


def test_a_broken_python_folder_gets_its_try_and_nothing_else_is_judged(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch)
    folder = rig.data / "deploy"
    folder.mkdir()
    (folder / "uv.lock").write_text("")  # a release with no .venv at all
    (tmp_path / "agents" / "com.agent-infra.hub.plist").write_text("")
    started: list[str] = []
    monkeypatch.setattr(kr.venv_repair, "start", started.append)
    monkeypatch.setenv("HUB_VENV_REPAIR", "on")
    monkeypatch.setenv("HUB_KEEPER_ON", "hub")
    rig.is_ = {"hub": SILENT}
    held = hold.take(str(rig.data))
    assert held is not None
    rig.run(3)
    os.close(held)
    assert started == []  # never beside a deploy
    rig.run(1)
    assert started == [str(rig.data)]
    state = json.loads((rig.run_dir / "keeper.json").read_text())
    assert state["quiet"] == "the Python folder is being mended" and rig.done() == []
    rig.run(6)
    assert started == [str(rig.data)]  # one try; the services are judged again, as ever
    assert any(x.startswith("kill SIGTERM") for x in rig.done())
