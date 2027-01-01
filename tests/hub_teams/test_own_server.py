"""A team created with the switch on runs in a tmux server of its own (F8): one server that dies or loses its socket takes
one team with it, not all of them. Teams that are there already stay where they are."""

from __future__ import annotations

import os
import subprocess

from hub_teams import provision, supervisor
from hub_teams.tmuxio import SERVERS_FILE
from tests.hub_teams.conftest import on_server
from tests.hub_teams.fakes import hub_payload
from tests.hub_teams.test_engine import needs_tmux, rig, wait_for  # noqa: F401

pytestmark = needs_tmux


def on_the_default_server() -> str:
    argv = on_server(os.environ["TMUX_TMPDIR"], "list-sessions", "-F", "#{session_name}")
    return subprocess.run(argv, capture_output=True, text=True).stdout


def made(rig, monkeypatch, on):  # noqa: F811
    rig.tmux.servers = rig.reg.base / SERVERS_FILE
    monkeypatch.delenv("HUB_TEAM_OWN_TMUX", raising=False)
    if on:
        (rig.reg.base / provision.OWN_SWITCH).touch()
    assert rig.provision().ok
    s = rig.spec()
    assert wait_for(lambda: all(rig.launcher.member_alive(s, m) for m in s.members))
    return s


def test_switched_on_a_new_team_has_a_server_of_its_own(rig, monkeypatch):  # noqa: F811
    s = made(rig, monkeypatch, on=True)
    assert rig.tmux.label(s.tmux_session) == s.tmux_session
    assert s.tmux_session not in on_the_default_server()
    pid, sock = rig.tmux.server(s.tmux_session)
    own = os.path.realpath(os.environ["TMUX_TMPDIR"])
    assert os.path.realpath(sock).startswith(own + os.sep) and sock.endswith(s.tmux_session)
    for _ in range(2):
        rig.now += 60
        rig.sup.tick()
    assert not [e for e, _ in rig.events if e == "member_restart"]


def test_switched_off_a_new_team_is_where_every_team_was(rig, monkeypatch):  # noqa: F811
    s = made(rig, monkeypatch, on=False)
    assert rig.tmux.label(s.tmux_session) == "" and s.tmux_session in on_the_default_server()
    # switched on later, a team that is here already does not move
    (rig.reg.base / provision.OWN_SWITCH).touch()
    rig.prov._choose_server(s)
    assert rig.tmux.label(s.tmux_session) == ""


def test_a_lost_socket_of_a_teams_own_server_is_said_for_that_team(rig, monkeypatch):  # noqa: F811
    monkeypatch.delenv("HUB_TMUX_REPAIR", raising=False)
    s = made(rig, monkeypatch, on=True)
    rig.sup.tick()  # a server that answers is written down
    pid, sock = rig.tmux.server(s.tmux_session)
    assert os.path.realpath(sock).startswith(os.path.realpath(os.environ["TMUX_TMPDIR"]) + os.sep)
    os.unlink(sock)
    try:
        rig.hub.requested.append({"id": "while-gone", "action": "start"})
        rig.hub.dms.clear()
        for _ in range(2):
            rig.now += 60
            rig.sup.tick()
            rig.sup.await_runs(0)
        assert "while-gone" not in rig.hub.claimed and not os.path.exists(sock)
        assert not [e for e, _ in rig.events if e == "member_restart"]
        said = [text for _, text, data in rig.hub.dms if data.get("kind") == "tmux_socket_gone"]
        assert (
            len(said) == 1 and f"team {rig.slug} is" in said[0] and f"kill -USR1 {pid}." in said[0]
        )
    finally:
        os.kill(pid, supervisor.signal.SIGUSR1)  # the server of this test makes its socket again
        assert wait_for(lambda: os.path.exists(sock))


def test_a_damaged_list_of_servers_is_read_from_its_good_copy_and_said_once(rig, monkeypatch):  # noqa: F811
    s = made(rig, monkeypatch, on=True)
    listed = rig.tmux.servers
    for spoil in (
        lambda: listed.write_text("{half"),
        lambda: listed.write_text("[]"),
        listed.unlink,
    ):
        spoil()
        assert rig.tmux.label(s.tmux_session) == s.tmux_session and rig.tmux.damaged
    for _ in range(3):
        rig.now += 60
        rig.sup.tick()
    assert [e for e, _ in rig.events if e == "servers_file_damaged"] == ["servers_file_damaged"]
    assert not [e for e, _ in rig.events if e == "member_restart"]


def test_one_teams_lost_socket_does_not_stop_the_rings_of_the_others(rig, monkeypatch):  # noqa: F811
    monkeypatch.delenv("HUB_TMUX_REPAIR", raising=False)
    own = made(rig, monkeypatch, on=True)
    (rig.reg.base / provision.OWN_SWITCH).unlink()
    other = f"{rig.slug}b"
    rig.hub.payloads["RUN2"] = hub_payload(other, str(rig.tmp / "projb"), "RUN2")
    assert rig.prov.create("RUN2", rig.hub.payloads["RUN2"]).ok
    default = rig.reg.load(other)[0]
    assert wait_for(lambda: all(rig.launcher.member_alive(default, m) for m in default.members))
    rig.sup.tick()
    pid, sock = rig.tmux.server(own.tmux_session)
    assert os.path.realpath(sock).startswith(os.path.realpath(os.environ["TMUX_TMPDIR"]) + os.sep)
    typed: list[str] = []
    monkeypatch.setattr(rig.tmux, "type", lambda session, *_a, **_kw: typed.append(session) or "")
    rig.hub.doorbells = lambda host: [own.lead.agent_id, default.lead.agent_id]
    os.unlink(sock)
    try:
        rig.sup.await_runs(0)
        assert typed == [default.tmux_session]
        assert {m.agent_id for m in default.members} == set(rig.sup._sleepers_here())
    finally:
        os.kill(pid, supervisor.signal.SIGUSR1)
        assert wait_for(lambda: os.path.exists(sock))
        rig.tmux.kill_session(default.tmux_session)
