"""A team member can start on Linux: tokens in private files where there is no Keychain, and the guard's readings from /proc.
The Linux here is made up (the platform is set, /proc is a folder), so the tests run on the Mini like any other."""

from __future__ import annotations

import os
import stat
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from hub_channel import registration
from hub_teams import guard, launcher, runtime, secrets
from hub_teams.spec import parse_spec, spec_dict_from_hub
from tests.hub_teams.fakes import hub_payload

TOKEN = "ahk_made_up_value"  # not a token of anything
AGENT = "kg-lead-1"


@pytest.fixture
def linux(tmp_path, monkeypatch) -> Path:
    monkeypatch.setattr(secrets, "PLATFORM", "linux")
    monkeypatch.setenv("TEAMS_STATE_DIR", str(tmp_path / "state"))
    return tmp_path / "state" / "tokens"


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def team(tmp_path: Path):
    d = spec_dict_from_hub(hub_payload("kiln", str(tmp_path / "home")))
    d["run_id"] = "R"
    return parse_spec(d, (tmp_path,))


def printed(command: str) -> str:
    """What the shell of launch.sh gets from the token command."""
    r = subprocess.run(["bash", "-c", f'printf %s "$({command} || true)"'], capture_output=True, text=True, check=True)  # fmt: skip
    return r.stdout


def test_the_store_is_files_only_where_there_is_no_keychain(linux, monkeypatch):
    assert isinstance(secrets.default_store(), secrets.FileStore)
    monkeypatch.setattr(secrets, "PLATFORM", "darwin")
    secrets.FileStore().set(AGENT, TOKEN)  # a file lying there changes nothing on a Mac
    assert isinstance(secrets.default_store(), secrets.KeychainStore)
    command = launcher.token_command(team(linux.parent), team(linux.parent).lead)
    assert command.startswith("security ") and str(linux) not in command


def test_a_token_is_kept_private_and_can_be_removed(linux):
    store = secrets.FileStore()
    assert store.folder == linux and store.get(AGENT) is None
    old = os.umask(0o000)
    try:
        store.set(AGENT, TOKEN)
        store.set(AGENT, TOKEN + "2")  # a new one replaces it
    finally:
        os.umask(old)
    assert (mode(linux), mode(linux / AGENT)) == (0o700, 0o600)
    assert store.get(AGENT) == TOKEN + "2" and [p.name for p in linux.iterdir()] == [AGENT]
    store.delete(AGENT)
    store.delete(AGENT)
    assert store.get(AGENT) is None


@pytest.mark.parametrize("what", ["file_mode", "folder_mode", "link", "folder_link", "owner"])
def test_a_token_file_that_is_not_private_is_not_read(linux, monkeypatch, capsys, what):
    store = secrets.FileStore()
    store.set(AGENT, TOKEN)
    assert store.get(AGENT) == TOKEN
    if what == "file_mode":
        (linux / AGENT).chmod(0o640)
    elif what == "folder_mode":
        linux.chmod(0o750)
    elif what == "link":
        real = linux.parent / "elsewhere"
        (linux / AGENT).rename(real)
        (linux / AGENT).symlink_to(real)
    elif what == "folder_link":
        real = linux.parent / "elsewhere"
        linux.rename(real)
        linux.symlink_to(real)
    else:
        me = os.geteuid()
        monkeypatch.setattr(secrets.os, "geteuid", lambda: me + 1)
    assert store.get(AGENT) is None
    said = capsys.readouterr()
    assert "token not read" in said.err and TOKEN not in said.err + said.out


def test_an_id_that_is_not_a_plain_name_and_a_value_of_two_lines_are_refused(linux):
    store = secrets.FileStore()
    store.set(AGENT, TOKEN)
    (linux.parent / "outside").write_text(TOKEN)
    (linux.parent / "outside").chmod(0o600)
    for bad in ("../outside", ".hidden", "", "a/b"):
        assert store.get(bad) is None
        for call in (lambda b=bad: store.set(b, TOKEN), lambda b=bad: store.delete(b)):
            with pytest.raises(RuntimeError) as e:
                call()
            assert TOKEN not in str(e.value)
    for value in ("", "a\nb", "a\x00b"):
        with pytest.raises(RuntimeError):
            store.set(AGENT, value)
    assert store.get(AGENT) == TOKEN and (linux.parent / "outside").exists()


def test_launch_sh_reads_the_token_from_the_file_by_the_same_rules(linux):
    spec = team(linux.parent)
    m = spec.lead
    text = launcher.render_launch_sh(spec, m, "http://127.0.0.1:8700")
    assert "security " not in text and "Keychain" not in text and "no private token file" in text
    command = launcher.token_command(spec, m)
    assert command in text and printed(command) == ""
    secrets.FileStore().set(m.agent_id, TOKEN)
    assert printed(command) == TOKEN and TOKEN not in command + text
    (linux / m.agent_id).chmod(0o604)
    assert printed(command) == ""
    for adopted in (False, True):  # no second Keychain item to fall back to here
        assert "security " not in launcher.token_command(spec, replace(m, existing=adopted))


def test_the_error_without_a_provisioner_token_names_the_file(linux, monkeypatch):
    monkeypatch.delenv("TEAM_PROVISIONER_TOKEN", raising=False)
    with pytest.raises(RuntimeError) as e:
        runtime.build()
    assert str(linux / "team-provisioner") in str(e.value) and "Keychain" not in str(e.value)


def test_managed_settings_are_where_the_system_keeps_them():
    assert str(registration.managed_path("linux")) == "/etc/claude-code/managed-settings.json"
    assert str(registration.managed_path("darwin")).startswith("/Library/Application Support/")


def proc_of(root: Path, pid: str, environ: bytes | None) -> None:
    (root / pid).mkdir(parents=True)
    if environ is None:
        (root / pid / "environ").mkdir()  # cannot be read, as another user's process cannot
    else:
        (root / pid / "environ").write_bytes(environ)


def test_the_tags_come_from_proc_and_what_cannot_be_read_is_nobodys(tmp_path, monkeypatch):
    proc = tmp_path / "proc"
    tag = b"AGENT_TEAM_AGENT="
    proc_of(proc, "11", b"PATH=/usr/bin\0HUB_TOKEN=" + TOKEN.encode() + b"\0" + tag + b"kg-eng-1\0")
    proc_of(proc, "12", None)
    proc_of(
        proc, "13", b"NOTE=say " + tag + b"kg-eng-2\0X" + tag + b"kg-eng-3\0"
    )  # in a value, or another name
    proc_of(proc, "14", tag + b"two words\0")
    proc_of(proc, "15", tag + b"\0")
    proc_of(proc, "self", tag + b"kg-eng-4\0")
    (proc / "16").mkdir()  # gone between the listing and the read
    monkeypatch.setattr(guard.subprocess, "run", lambda *a, **k: pytest.fail("no `ps -E` on Linux"))
    assert guard.read_tags("linux", proc) == {11: "kg-eng-1"}
    assert guard.read_tags("linux", tmp_path / "no-proc") == {}


def test_lsof_is_looked_for_where_linux_has_it(monkeypatch):
    assert guard.lsof_path("darwin") == "/usr/sbin/lsof"
    monkeypatch.setattr(guard.shutil, "which", lambda _n: "/opt/x/lsof")
    assert guard.lsof_path("linux") == "/opt/x/lsof"
    monkeypatch.setattr(guard.shutil, "which", lambda _n: None)
    assert guard.lsof_path("linux") == "/usr/bin/lsof"
