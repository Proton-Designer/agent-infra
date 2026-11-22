"""The node resolves a resume request from what SessionStart recorded on THIS machine."""

import json
import os

import pytest

from hub_node.actions import Rejected
from hub_node.session import SessionResolver
from tests.hub_node.test_client import SESSION, register_session, settings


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
    with pytest.raises(Rejected) as e:
        fn(*a)
    return e.value.code


def test_a_recorded_session_resolves_to_its_own_cwd_config_dir_and_token_file(home):
    got = resolver(home)(SESSION, {"session_id": SESSION})
    assert got.cwd == home / "proj" and got.config_dir == home / ".claude-b"
    cfg = json.loads(got.mcp_config.read_text())
    assert cfg["mcpServers"]["hub"]["env"] == {
        "HUB_URL": "http://127.0.0.1:1",
        "HUB_TOKEN_FILE": str(home / "sessions" / f"{SESSION}.token"),
    }


def test_the_hub_cannot_override_what_the_machine_recorded(home):
    other = home.parent / "elsewhere"
    other.mkdir()
    got = resolver(home)(
        SESSION, {"session_id": SESSION, "cwd": str(other), "config_dir": str(other)}
    )
    assert got.cwd == home / "proj" and got.config_dir == home / ".claude-b"


def test_no_record_means_refuse_unless_hints_sit_under_configured_roots(home, tmp_path):
    other = "3f2b8c1e-5a47-4d9e-8b6a-1c2d3e4f5aff"
    (home / "sessions" / f"{other}.token").write_text("ahk_x")
    os.chmod(home / "sessions" / f"{other}.token", 0o600)
    r = resolver(home)
    assert code(r, other, {"session_id": other}) == "unknown_session"
    hints = {"session_id": other, "cwd": str(home / "proj"), "config_dir": str(home / ".claude-b")}
    assert code(r, other, hints) == "cwd_not_allowed"  # default roots: none
    ok = resolver(home, project_roots=(home / "proj",), config_roots=(home / ".claude-b",))
    assert ok(other, hints).cwd == home / "proj"
    wrong = resolver(home, project_roots=(home / "other",), config_roots=(home / ".claude-b",))
    assert code(wrong, other, hints) == "cwd_not_allowed"
    cfg_wrong = resolver(home, project_roots=(home / "proj",), config_roots=(home / "x",))
    assert code(cfg_wrong, other, hints) == "config_dir_not_allowed"
    outside = {"session_id": other, "cwd": "/tmp", "config_dir": str(home / ".claude-b")}
    assert code(ok, other, outside) == "bad_cwd"  # outside $HOME is refused before the roots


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
