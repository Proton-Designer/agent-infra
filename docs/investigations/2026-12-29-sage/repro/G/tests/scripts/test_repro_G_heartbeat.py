"""Item 21: the heartbeat as shipped. PASS = as described in the findings."""

from __future__ import annotations

from tests.scripts.test_heartbeat import NTFY, PING, Rig


def test_with_no_url_set_a_dead_hub_says_nothing_and_exits_healthy(tmp_path):
    r = Rig(tmp_path)
    r.down("hub")
    r.down("brain")
    for _ in range(5):
        got = r.run(HUB_HEARTBEAT_URL="", HUB_HEARTBEAT_NTFY="")
        assert got.returncode == 0 and got.stdout + got.stderr == ""
    assert r.calls() == []  # it does not even look


def test_ntfy_only_tells_of_a_dead_hub_but_not_when_the_home_network_is_down(tmp_path):
    r = Rig(tmp_path)
    r.down("hub")
    r.down("ntfy")  # no internet, or ntfy.sh itself is down
    for _ in range(10):
        r.run(HUB_HEARTBEAT_URL="")
    assert not (r.data / "heartbeat" / "alerted").exists()
    assert "ping" not in r.calls()


def test_url_only_stops_pinging_when_the_hub_dies(tmp_path):
    r = Rig(tmp_path)
    assert r.run(HUB_HEARTBEAT_NTFY="").returncode == 0 and r.calls()[-1] == "ping"
    r.down("hub")
    for _ in range(5):
        r.run(HUB_HEARTBEAT_NTFY="")
    assert "ping" not in r.calls()
    assert PING and NTFY
