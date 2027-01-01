"""Phase 4: a beat only after a pass with no error of the supervisor's own, one supervisor a state folder, and a damaged team
record does not leave a team that nobody looks after."""

from __future__ import annotations

import os

import httpx
import pytest

from hub_teams import __main__ as entry
from hub_teams import supervisor
from hub_teams.api import ApiError
from hub_teams.registry import Registry
from ops.keeper_table import TABLE
from tests.hub_teams.test_engine import needs_tmux, rig, wait_for  # noqa: F401
from tests.hub_teams.test_identity import E1, SID, idrig  # noqa: F401


@pytest.fixture
def beaten(monkeypatch):
    got: list[str] = []
    monkeypatch.setattr(supervisor.beats, "beat", lambda service, part: got.append(part))
    return got


def test_the_supervisor_and_the_keeper_name_the_same_parts():
    (row,) = [s for s in TABLE if s.name == supervisor.SERVICE]
    assert [part for part, _ in row.parts] == supervisor.PARTS


@pytest.mark.parametrize(
    ("error", "away"),
    [
        (ApiError(503), True),
        (httpx.ConnectError("no"), True),
        (ConnectionRefusedError(), True),
        (ValueError("a bug"), False),
        (OSError(28, "no space left"), False),
    ],
)
def test_a_hub_that_is_away_is_not_the_programs_fault(error, away):
    assert supervisor.hub_away(error) is away


def test_a_second_supervisor_on_the_same_state_folder_does_not_start(tmp_path):
    first = entry.only_one(tmp_path)
    assert first is not None and entry.only_one(tmp_path) is None
    entry.os.close(first)
    assert (again := entry.only_one(tmp_path)) is not None
    entry.os.close(again)


@needs_tmux
def test_the_main_loop_beats_only_after_a_pass_without_its_own_error(rig, beaten, monkeypatch):  # noqa: F811
    assert rig.provision().ok

    def fails(error):
        def supervise(*a):
            raise error

        return supervise

    monkeypatch.setattr(rig.sup, "supervise", fails(ValueError("a bug")))
    rig.sup.tick()
    assert beaten == []
    monkeypatch.setattr(rig.sup, "supervise", fails(ApiError(500)))
    rig.sup.tick()
    assert "main" in beaten


@needs_tmux
def test_a_hub_that_cannot_be_reached_does_not_silence_the_main_loop(rig, beaten, monkeypatch):  # noqa: F811
    assert rig.provision().ok

    def gone(host):
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(rig.hub, "list_requested_runs", gone)
    rig.sup.tick()  # phase 10: the pass goes on to the teams instead of ending here
    assert "main" in beaten
    beaten.clear()
    monkeypatch.setattr(rig.hub, "list_requested_runs", lambda host: (_ for _ in ()).throw(KeyError("a bug")))  # fmt: skip
    with pytest.raises(KeyError):
        rig.sup.tick()
    assert beaten == []


@needs_tmux
def test_one_team_that_always_fails_does_not_silence_the_others(rig, beaten, monkeypatch):  # noqa: F811
    assert rig.provision().ok
    seen: list[int] = []

    def first_fails(*a):
        seen.append(1)
        if len(seen) % 2:
            raise ValueError("a bug in one team")

    monkeypatch.setattr(rig.sup, "supervise", first_fails)
    monkeypatch.setattr(rig.reg, "slugs", lambda: [rig.slug, rig.slug])
    rig.sup.tick()
    assert len(seen) == 2 and "main" in beaten


@needs_tmux
def test_the_member_reports_say_whether_the_pass_was_its_own_failure(rig, monkeypatch):  # noqa: F811
    assert rig.provision().ok
    assert rig.sup.heartbeat() is True

    def report(*a):
        raise KeyError("a bug")

    monkeypatch.setattr(rig.sup, "_report", report)
    assert rig.sup.heartbeat() is False


@needs_tmux
def test_a_damaged_record_is_read_from_its_good_copy_and_the_lead_told_once(rig):  # noqa: F811
    assert rig.provision().ok
    record = rig.reg.base / "teams" / f"{rig.slug}.json"
    record.write_text("{not json")
    loaded = rig.reg.load(rig.slug)
    assert loaded and loaded[1] == "running" and rig.slug in rig.reg.damaged
    before = len(rig.hub.dms)
    rig.hub.fail["send_dm"] = 1
    rig.sup.tick()  # the hub was away: asked again
    rig.sup.tick()
    rig.sup.tick()
    told = [d for d in rig.hub.dms[before:] if "cannot be read" in d[1]]
    assert len(told) == 1 and told[0][0] == rig.lead
    rig.reg.set_status(rig.slug, "paused")  # a write puts the record right
    assert rig.reg.status(rig.slug) == "paused" and rig.slug not in rig.reg.damaged


@needs_tmux
def test_a_team_of_before_gets_its_good_copy_at_the_first_read(rig):  # noqa: F811
    assert rig.provision().ok
    copy = rig.reg.base / "teams" / f"{rig.slug}.json.good"
    copy.unlink()
    assert rig.reg.load(rig.slug) and copy.is_file()


def test_a_team_that_was_removed_is_not_brought_back_by_its_copy(tmp_path):
    reg = Registry(tmp_path)
    (tmp_path / "teams" / "x.json.good").write_text('{"status": "running", "spec": {}}')
    assert reg.load("x") is None and reg.status("x") is None and reg.slugs() == []


def hub_gone(hub, monkeypatch) -> None:
    """Every question to the hub fails the way it does while it is restarting or down."""

    def refused(*a, **k):
        raise httpx.ConnectError("refused")

    for name in dir(hub):
        if not name.startswith("_") and callable(getattr(hub, name)):
            monkeypatch.setattr(hub, name, refused)


@needs_tmux
def test_a_member_that_dies_while_the_hub_is_away_is_started_again_once(rig, monkeypatch):  # noqa: F811
    assert rig.provision().ok
    s = rig.spec()
    lead = s.lead
    assert wait_for(lambda: rig.launcher.member_alive(s, lead))
    # it has crashed often: the word about that goes to the hub just BEFORE the restart, and must not stop it
    mem = rig.sup.reg.memory(s.slug)
    mem.setdefault("restarts", {})[lead.agent_id] = [rig.now - 550 + i for i in range(supervisor.CRASHLOOP_N)]  # fmt: skip
    rig.sup.reg.save_memory(s.slug, mem)
    hub_gone(rig.hub, monkeypatch)
    rig.tmux.kill_window(s.tmux_session, lead.window)
    rig.sup.tick()
    assert wait_for(lambda: rig.launcher.member_alive(s, lead)), rig.events
    for _ in range(3):
        rig.now += 400
        rig.sup.tick()
    assert sum(e == "member_restart" for e, _ in rig.events) == 1
    assert rig.tmux.windows(s.tmux_session).count(lead.window) == 1


def test_an_adopted_member_comes_back_once_while_the_hub_is_away(idrig, monkeypatch):  # noqa: F811
    for a in SID:
        idrig.host.claude(a)
    idrig.tick(10)
    hub_gone(idrig.hub, monkeypatch)
    idrig.host.die("eng1")
    idrig.tick(40)
    assert idrig.host.opened == [E1] and idrig.host.killed == []
    idrig.tick(120)
    assert idrig.host.opened == [E1]


def lose_the_socket(rig):  # noqa: F811
    """A provisioned team whose tmux server was written down, then the server's socket file removed. Returns (pid, socket)."""
    assert rig.provision().ok
    s = rig.spec()
    assert wait_for(lambda: all(rig.launcher.member_alive(s, m) for m in s.members))
    rig.sup.tick()  # a server that answers is written down
    pid, sock = rig.tmux.server()
    own = os.path.realpath(os.environ["TMUX_TMPDIR"])
    assert os.path.realpath(sock).startswith(
        own + os.sep
    )  # never the server the real teams live in
    os.unlink(sock)
    return pid, sock


@needs_tmux
def test_a_lost_socket_file_starts_nobody_twice_and_takes_up_no_run(rig, monkeypatch):  # noqa: F811
    monkeypatch.delenv("HUB_TMUX_REPAIR", raising=False)
    pid, sock = lose_the_socket(rig)
    note = (rig.sup.reg.base / supervisor.SERVER_NOTE).read_text()
    rig.hub.requested.append({"id": "while-gone", "action": "start"})
    rig.hub.dms.clear()
    for _ in range(3):
        rig.now += 60
        rig.sup.tick()
        rig.sup.await_runs(0)
    assert "while-gone" not in rig.hub.claimed and not os.path.exists(sock)
    assert (rig.sup.reg.base / supervisor.SERVER_NOTE).read_text() == note  # no second server
    assert not [e for e, _ in rig.events if e == "member_restart"]
    # practice: one line in the log and one message to the lead for the whole event, with the command
    assert [k["did"] for e, k in rig.events if e == "tmux_socket_gone"] == [
        "would ask for it again"
    ]
    said = [(to, text) for to, text, data in rig.hub.dms if data.get("kind") == "tmux_socket_gone"]
    assert [to for to, _ in said] == [rig.spec().lead.agent_id]
    assert f"kill -USR1 {pid}." in said[0][1]


@needs_tmux
def test_a_lost_socket_is_asked_for_when_switched_on_and_said_only_if_that_fails(rig, monkeypatch):  # noqa: F811
    monkeypatch.delenv("HUB_TMUX_REPAIR", raising=False)
    pid, sock = lose_the_socket(rig)
    rig.hub.dms.clear()
    (rig.sup.reg.base / supervisor.REPAIR_SWITCH).touch()  # the switch a person can set
    with monkeypatch.context() as deaf:  # the server does not hear the ask
        asked: list[int] = []
        deaf.setattr(supervisor.os, "kill", lambda p, _sig: asked.append(p))
        rig.sup.tick()
        rig.sup.tick()
        assert asked == [pid]  # not at every pass
        rig.now += 30
        rig.sup.tick()
        assert asked == [pid, pid] and not rig.hub.dms
        rig.now += 31
        rig.sup.tick()
        assert [data["kind"] for _, _, data in rig.hub.dms] == ["tmux_socket_gone"]
    rig.now += 30
    rig.sup.tick()  # now it hears
    assert wait_for(lambda: os.path.exists(sock))
    assert rig.tmux.server()[0] == pid
    rig.now += 60
    rig.sup.tick()
    assert len(rig.hub.dms) == 1
    assert not [e for e, _ in rig.events if e == "member_restart"]
