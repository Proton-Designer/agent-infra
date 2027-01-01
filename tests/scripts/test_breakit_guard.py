"""The drill may reach only its own copy: each way it could reach the live system is refused, and it ends only what it started."""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.breakit import copy, guard, ledger, team


@pytest.mark.parametrize(
    "name",
    [
        "Library/Application Support/agent-infra",
        "Library/Application Support/agent-infra/drill",
        "Library/Logs/agent-infra",
        "Library/LaunchAgents",
        ".local/state/agent-teams/x",
        ".local/state/agent-jobs",
        ".config/agent-infra",
        ".claude",
        "dev",
        "dev/agent-infra/drill",
        "Library",  # holds live folders
        "",  # the home folder itself
    ],
)
def test_the_copys_folder_is_never_a_live_one_nor_around_or_in_one(
    tmp_path: Path, name: str
) -> None:
    with pytest.raises(guard.Refused):
        guard.root(tmp_path / name, tmp_path)


def test_a_folder_of_its_own_is_taken_and_a_link_to_a_live_one_is_not(tmp_path: Path) -> None:
    assert guard.root(tmp_path / "drill-run", tmp_path) == (tmp_path / "drill-run").resolve()
    (tmp_path / "dev").mkdir()
    (tmp_path / "innocent").symlink_to(tmp_path / "dev")
    with pytest.raises(guard.Refused):
        guard.root(tmp_path / "innocent", tmp_path)


@pytest.mark.parametrize("number", [*sorted(guard.LIVE_PORTS), 80, 18699, 18800])
def test_only_the_drills_ports(number: int) -> None:
    with pytest.raises(guard.Refused):
        guard.port(number)


def test_a_port_in_use_is_refused_before_a_start() -> None:
    with socket.socket() as s:
        for number in guard.PORTS:
            try:
                s.bind(("127.0.0.1", number))
                break
            except OSError:
                continue
        s.listen()
        with pytest.raises(guard.Refused):
            guard.port(number, free=True)


@pytest.mark.parametrize(
    "name", ["com.agent-infra.hub", "com.agent-infra.team-supervisor", guard.LABEL_PREFIX, ""]
)
def test_only_the_drills_labels(name: str) -> None:
    with pytest.raises(guard.Refused):
        guard.label(name)
    assert guard.label(guard.LABEL_PREFIX + "hub") == "com.agent-infra-drill.hub"


def _env(root: Path, **more: str) -> dict[str, str]:
    (root / "tmux").mkdir(exist_ok=True)
    base = {
        "HOME": str(root / "home"),
        "TMPDIR": str(root / "tmp"),
        "TMUX_TMPDIR": str(root / "tmux"),
        "PATH": "/usr/bin:/bin",
    }
    return {**base, **more}


@pytest.mark.parametrize(
    "setting",
    [
        {"HOME": "/Users/somebody"},
        {"TMPDIR": "/tmp"},
        {"HUB_DB_PATH": "/Users/somebody/Library/Application Support/agent-infra/hub.db"},
        {"TEAMS_STATE_DIR": "/Users/somebody/.local/state/agent-teams"},
        {"TEAM_HUB_URL": "http://127.0.0.1:8700"},
        {"HUB_NTFY_URL": "https://ntfy.sh/a-topic"},
        {"BRAIN_MCP_PORT": "8710"},
        {"NEO4J_URI": "bolt://127.0.0.1:7687"},
        {"HUB_URL": "http://localhost:18701"},
        {"TMUX": "/private/tmp/tmux-501/default,1,0"},
    ],
)
def test_a_setting_that_points_outside_the_copy_is_refused(
    tmp_path: Path, setting: dict[str, str]
) -> None:
    with pytest.raises(guard.Refused):
        guard.env(_env(tmp_path, **setting), tmp_path)


@pytest.mark.parametrize("missing", ["HOME", "TMPDIR", "TMUX_TMPDIR"])
def test_without_its_own_home_and_temp_folders_nothing_starts(tmp_path: Path, missing: str) -> None:
    settings = _env(tmp_path)
    del settings[missing]
    with pytest.raises(guard.Refused):
        guard.env(settings, tmp_path)


def test_the_copys_own_settings_are_taken(tmp_path: Path) -> None:
    settings = _env(
        tmp_path,
        HUB_DB_PATH=str(tmp_path / "data" / "hub.db"),
        TEAM_HUB_URL="http://127.0.0.1:18700",
        BRAIN_MCP_PORT="18710",
    )
    assert guard.env(settings, tmp_path) == settings


def _sleeper(code: str = "import time; time.sleep(60)") -> subprocess.Popen[bytes]:
    return subprocess.Popen([sys.executable, "-c", code], start_new_session=True)


def _gone(p: subprocess.Popen[bytes]) -> bool:
    try:
        p.wait(timeout=10)
    except subprocess.TimeoutExpired:
        return False
    return True


def test_what_was_written_down_is_ended_also_by_a_later_run_and_nothing_else(
    tmp_path: Path,
) -> None:
    path = tmp_path / "started.jsonl"
    mine, frozen, other = _sleeper(), _sleeper(), _sleeper()
    try:
        first = ledger.Ledger(path)
        first.process(mine.pid, "hub")
        first.process(frozen.pid, "worker")
        os.killpg(frozen.pid, signal.SIGSTOP)
        with path.open("a") as f:
            f.write('{"pid": 12')  # a line cut by a crash
        ended = ledger.Ledger(path).end_all()  # "the next run": it knows only the file
        assert _gone(mine) and _gone(frozen)
        assert len(ended) == 2 and other.poll() is None and not path.exists()
    finally:
        for p in (mine, frozen, other):
            if p.poll() is None:
                p.kill()
                p.wait()


def test_a_number_given_to_another_program_since_is_left_alone(tmp_path: Path) -> None:
    path = tmp_path / "started.jsonl"
    other = _sleeper()
    try:
        path.write_text(f'{{"pid": {other.pid}, "start": 1.0, "what": "an old one"}}\n')
        assert ledger.Ledger(path).end_all() == []
        assert other.poll() is None
    finally:
        other.kill()
        other.wait()


def test_a_process_that_ignores_term_is_killed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ledger, "GRACE_S", 0.5)
    stubborn = _sleeper(
        "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('ok', flush=True); time.sleep(60)"
    )
    try:
        mine = ledger.Ledger(tmp_path / "started.jsonl")
        mine.process(stubborn.pid, "hung helper")
        mine.end_all()
        assert _gone(stubborn)
    finally:
        if stubborn.poll() is None:
            stubborn.kill()
            stubborn.wait()


def test_jobs_are_booted_out_first_and_only_the_drills(tmp_path: Path) -> None:
    said: list[list[str]] = []
    mine = ledger.Ledger(tmp_path / "started.jsonl", launchctl=lambda args: said.append(args) or 0)
    mine.job(guard.LABEL_PREFIX + "hub")
    with pytest.raises(guard.Refused):
        mine.job("com.agent-infra.hub")
    assert mine.end_all() == [guard.LABEL_PREFIX + "hub"]
    assert said == [["bootout", f"gui/{os.getuid()}/{guard.LABEL_PREFIX}hub"]]


def test_a_live_label_written_into_the_file_is_not_booted_out(tmp_path: Path) -> None:
    said: list[list[str]] = []
    path = tmp_path / "started.jsonl"
    path.write_text('{"label": "com.agent-infra.hub"}\n')
    ended = ledger.Ledger(path, launchctl=lambda args: said.append(args) or 0).end_all()
    assert said == [] and ended[0].startswith("left alone:")


def test_the_drill_never_writes_itself_down(tmp_path: Path) -> None:
    mine = ledger.Ledger(tmp_path / "started.jsonl")
    for pid in (0, 1, os.getpid(), os.getppid()):
        with pytest.raises(guard.Refused):
            mine.process(pid, "me")


def test_only_a_disk_in_the_drills_folder_is_detached(tmp_path: Path) -> None:
    base = tmp_path / "base"
    base.mkdir()
    path = base / "started.jsonl"
    path.write_text(f'{{"mount": "{tmp_path}/elsewhere"}}\n{{"mount": "{base}/run/disk"}}\n')
    asked: list[Path] = []
    mine = ledger.Ledger(path)
    mine.detach = lambda folder: asked.append(folder) or True  # type: ignore[method-assign]
    ended = mine.end_all()
    assert asked == [(base / "run" / "disk").resolve()] and ended[0].startswith("left alone:")
    with pytest.raises(guard.Refused):
        mine.mount(tmp_path / "elsewhere")


def test_a_second_drill_is_refused_while_one_runs(tmp_path: Path) -> None:
    held = ledger.only_one(tmp_path)
    with pytest.raises(guard.Refused):
        ledger.only_one(tmp_path)
    os.close(held)
    os.close(ledger.only_one(tmp_path))


def test_a_tmux_folder_that_is_not_there_is_refused(tmp_path: Path) -> None:
    settings = _env(tmp_path)
    (tmp_path / "tmux").rmdir()  # tmux would fall back to the live server's folder in /tmp
    with pytest.raises(guard.Refused):
        guard.env(settings, tmp_path)


def test_every_tmux_call_names_the_copys_socket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    said: list[list[str]] = []

    def run(argv: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        said.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(team.subprocess, "run", run)
    stand_in = SimpleNamespace(root=tmp_path.resolve(), env=dict)
    with pytest.raises(guard.Refused):  # no socket folder: nothing is asked of tmux at all
        team.tmux(stand_in, "kill-server")  # type: ignore[arg-type]
    assert said == []
    socket_path = team.socket_of(tmp_path.resolve())
    socket_path.parent.mkdir(parents=True)
    team.tmux(stand_in, "kill-server")  # type: ignore[arg-type]
    assert said == [["tmux", "-S", str(socket_path), "kill-server"]]


def test_the_takeover_flags_go_only_to_code_that_takes_them(tmp_path: Path) -> None:
    (tmp_path / "ops").mkdir()
    script = tmp_path / "ops" / "supervise.py"
    script.write_text("def run(cmd): ...\n")
    assert "--name" not in copy.chain(tmp_path, ["svc"], "hub", tmp_path, "on")
    script.write_text('options = {"--takeover": "off"}\n')
    assert copy.chain(tmp_path, ["svc"], "hub", tmp_path, "on")[-8:] == [
        "--name",
        "hub",
        "--run-dir",
        str(tmp_path / "run"),
        "--takeover",
        "on",
        "--",
        "svc",
    ]
