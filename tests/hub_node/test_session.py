"""The node resolves a resume request from what SessionStart recorded on THIS machine."""

import json
import os
import socket
import tempfile
from pathlib import Path

import pytest

from hub_node.actions import Rejected
from hub_node.session import SessionResolver
from tests.hub_node.test_client import AGENT, SESSION, register_session, settings


@pytest.fixture
def home(tmp_path):
    h = tmp_path.resolve() / "home"
    (h / ".claude-b").mkdir(parents=True)
    (h / "proj").mkdir()
    register_session(h)
    return h


def resolver(home, **kw):
    return SessionResolver(settings(home, **kw))


def code(fn, *a):
    if len(a) == 2:
        a = (*a, "resume")
    with pytest.raises(Rejected) as e:
        fn(*a)
    return e.value.code


def test_a_recorded_session_resolves_to_its_own_cwd_config_dir_and_token_file(home):
    got = resolver(home)(SESSION, {"session_id": SESSION}, "resume")
    assert got.cwd == home / "proj" and got.config_dir == home / ".claude-b"
    cfg = json.loads((got.mcp_config or home).read_text())
    assert cfg["mcpServers"]["hub"]["env"] == {
        "HUB_URL": "http://127.0.0.1:1",
        "HUB_TOKEN_FILE": str(home / "sessions" / f"{SESSION}.token"),
    }


def test_the_hub_cannot_override_what_the_machine_recorded(home):
    other = home.parent / "elsewhere"
    other.mkdir()
    got = resolver(home)(
        SESSION, {"session_id": SESSION, "cwd": str(other), "config_dir": str(other)}, "resume"
    )
    assert got.cwd == home / "proj" and got.config_dir == home / ".claude-b"


def test_no_record_means_unknown_session_and_hints_are_ignored(home):
    other = "3f2b8c1e-5a47-4d9e-8b6a-1c2d3e4f5aff"
    hints = {"session_id": other, "cwd": str(home / "proj"), "config_dir": str(home / ".claude-b")}
    for action in ("resume", "tmux"):
        assert code(resolver(home), other, hints, action) == "unknown_session"


def test_the_record_carries_the_agent_id_and_the_tmux_pane(home):
    r = resolver(home)
    got = r(SESSION, {"session_id": SESSION}, "tmux")
    assert (got.agent_id, got.tmux_pane, got.mcp_config) == (
        AGENT,
        "%12",
        None,
    )  # no config for tmux
    assert r(SESSION, {"session_id": SESSION}, "resume").agent_id == AGENT
    register_session(home, SESSION, tmux_pane=None)
    assert r(SESSION, {"session_id": SESSION}, "tmux").tmux_pane is None
    for bad in ("x;rm", "12", 5):
        register_session(home, SESSION, tmux_pane=bad)
        assert code(r, SESSION, {"session_id": SESSION}, "tmux") == "bad_pane"
    for bad in (None, "", "UPPER", "a b", 5, "x" * 70):
        register_session(home, SESSION, agent_id=bad)
        assert code(r, SESSION, {"session_id": SESSION}, "resume") == "bad_session_record"


def test_record_checks_session_id_owner_mode_symlink_and_paths(home, tmp_path):
    r = resolver(home)
    rec = home / "sessions" / f"{SESSION}.session.json"
    os.chmod(rec, 0o640)
    assert code(r, SESSION, {"session_id": SESSION}) == "bad_session_record"
    os.chmod(rec, 0o600)
    register_session(home, SESSION, session_id="3f2b8c1e-5a47-4d9e-8b6a-000000000000")
    assert (
        code(r, SESSION, {"session_id": SESSION}) == "bad_session_record"
    )  # names another session
    register_session(home, SESSION, cwd="/etc")
    assert code(r, SESSION, {"session_id": SESSION}) == "bad_cwd"
    register_session(home, SESSION, config_dir=str(tmp_path))  # outside $HOME
    assert code(r, SESSION, {"session_id": SESSION}) == "bad_config_dir"
    rec.write_text("{not json")
    assert code(r, SESSION, {"session_id": SESSION}) == "bad_session_record"
    rec.unlink()
    target = home / "real.json"
    target.write_text("{}")
    os.chmod(target, 0o600)
    os.symlink(target, rec)  # a symlinked record is not followed
    assert code(r, SESSION, {"session_id": SESSION}) in ("unknown_session", "bad_session_record")


def test_token_file_must_be_ours_private_regular_and_inside_the_session_dir(home, tmp_path):
    r = resolver(home)
    tok = home / "sessions" / f"{SESSION}.token"
    os.chmod(tok, 0o644)
    assert code(r, SESSION, {"session_id": SESSION}) == "bad_session_record"
    os.chmod(tok, 0o600)
    stray = home / "stray.token"
    stray.write_text("ahk_x")
    os.chmod(stray, 0o600)
    register_session(home, SESSION, token_file=str(stray))  # a record cannot point outside the dir
    assert code(r, SESSION, {"session_id": SESSION}) == "bad_token_file"
    register_session(home, SESSION)
    tok.unlink()
    assert code(r, SESSION, {"session_id": SESSION}) == "unknown_session"
    os.symlink(stray, tok)  # symlinked token file: not followed
    assert code(r, SESSION, {"session_id": SESSION}) in ("unknown_session", "bad_token_file")


def test_the_session_dir_itself_must_be_private(home):
    os.chmod(home / "sessions", 0o755)
    assert code(resolver(home), SESSION, {"session_id": SESSION}) == "bad_session_dir"


def test_the_node_misconfigured_without_uv_or_repo_is_refused(home):
    assert code(resolver(home, uv=""), SESSION, {"session_id": SESSION}) == "node_misconfigured"


def test_the_server_of_a_pane_is_a_tmux_socket_of_this_user_or_nothing(home):
    r = resolver(home)

    def recorded(value):
        register_session(home, SESSION, tmux_socket=value)
        return r(SESSION, {"session_id": SESSION}, "tmux").tmux_socket

    def refused(value):
        register_session(home, SESSION, tmux_socket=value)
        return code(r, SESSION, {"session_id": SESSION}, "tmux")

    assert recorded(None) is None  # an older record: the default server
    with tempfile.TemporaryDirectory(dir="/tmp") as short:  # a socket's path has 104 bytes
        folder = Path(short) / f"tmux-{os.getuid()}"
        folder.mkdir(mode=0o700)
        with socket.socket(socket.AF_UNIX) as s:
            s.bind(str(folder / "team-a"))
            assert recorded(str(folder / "team-a")) == str(folder / "team-a")
        (folder / "plain").write_text("")
        for bad in (
            str(folder / "plain"),
            str(Path(short) / "team-a"),  # not in a tmux folder
            f"{folder}/../tmux-{os.getuid()}/team-a",
            "team-a",
            5,
        ):
            assert refused(bad) == "bad_session_record", bad
        assert refused(str(folder / "gone")) == "pane_no_server"  # tried again, not given up
