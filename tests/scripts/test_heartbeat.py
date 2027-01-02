"""scripts/heartbeat.sh + install-heartbeat.sh (TASK-238) with a fake curl, security and memory_pressure only: nothing leaves
the machine, nothing touches a real LaunchAgents dir or Keychain."""

from __future__ import annotations

import os
import plistlib
import shutil
import stat
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from hub.messages import attention

ROOT = Path(__file__).resolve().parents[2]
TOKEN = "ahk_TESTTOKEN_heartbeat_do_not_leak"
PING = "https://hc.example/ping/SECRET-CHECK-ID"
NTFY = "https://ntfy.example/SECRET-TOPIC"


class Rig:
    def __init__(self, tmp: Path) -> None:
        self.tmp, self.data = tmp, tmp / "data"
        self.data.mkdir()
        bin_ = tmp / "bin"
        bin_.mkdir()
        # the fake records argv and the config it was fed, and fails the targets named in down_<name> files
        (bin_ / "curl").write_text(f"""#!/bin/bash
cfg="$(cat)"
printf '%s\\n' "$*" >>"{tmp}/argv"
url="$(printf '%s\\n' "$cfg" | sed -n 's/^url = "\\(.*\\)"$/\\1/p')"
case "$url" in *8700/readyz) name=readyz ;; *8700*) name=hub ;; *8710*) name=brain ;; *hc.example*) name=ping ;; *ntfy.example*) name=ntfy ;; *) name=other ;; esac
printf '%s\\n' "$name" >>"{tmp}/calls"
printf '%s\\n' "$cfg" >>"{tmp}/cfg_$name"
if [ "$name" = readyz ]; then [ -e "{tmp}/readyz" ] || exit 7
  case "$*" in *http_code*) printf 200 ;; *) cat "{tmp}/readyz" ;; esac; exit 0; fi
if [ -e "{tmp}/down_$name" ]; then printf 503; exit 0; fi
printf 200
""")
        (bin_ / "security").write_text(
            f'#!/bin/sh\n[ -e "{tmp}/no_keychain" ] && exit 44\necho "{TOKEN}"\n'
        )
        (bin_ / "memory_pressure").write_text(
            "#!/bin/sh\necho 'System-wide memory free percentage: 63%'\n"
        )
        for f in bin_.iterdir():
            f.chmod(0o755)
        self.bin = bin_

    def run(self, **env: str) -> subprocess.CompletedProcess[str]:
        e = {k: v for k, v in os.environ.items() if not k.startswith("HUB_")}
        e.update(
            CURL=str(self.bin / "curl"),
            SECURITY=str(self.bin / "security"),
            MEMORY_PRESSURE=str(self.bin / "memory_pressure"),
            AGENT_INFRA_DATA=str(self.data),
            HUB_HEARTBEAT_URL=PING,
            HUB_HEARTBEAT_NTFY=NTFY,
        )
        e.update(env)
        return subprocess.run(
            ["/bin/bash", str(ROOT / "scripts" / "heartbeat.sh")],
            env=e,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def calls(self) -> list[str]:
        p = self.tmp / "calls"
        got = p.read_text().split() if p.exists() else []
        p.write_text("")
        return got

    def down(self, name: str, is_down: bool = True) -> None:
        f = self.tmp / f"down_{name}"
        f.write_text("") if is_down else f.unlink()


def test_a_healthy_round_trip_pings_with_free_memory_and_leaks_nothing(tmp_path):
    r = Rig(tmp_path)
    got = r.run()
    assert got.returncode == 0, got.stderr
    assert r.calls() == ["hub", "brain", "ping"]
    assert f"Authorization: Bearer {TOKEN}" in (tmp_path / "cfg_hub").read_text()
    assert "/v1/inbox/peek" in (tmp_path / "cfg_hub").read_text()
    for other in ("brain", "ping"):
        assert TOKEN not in (tmp_path / f"cfg_{other}").read_text()
    assert 'data = "mem_free_pct=63"' in (tmp_path / "cfg_ping").read_text()
    # nothing secret on a command line or in the output
    seen = (tmp_path / "argv").read_text() + got.stdout + got.stderr
    assert TOKEN not in seen and "SECRET" not in seen


def test_a_failing_hub_or_brain_never_pings_and_three_in_a_row_alert_once(tmp_path):
    r = Rig(tmp_path)
    r.down("hub")
    for n in (1, 2):
        assert r.run().returncode == 1
        assert r.calls() == ["hub", "brain"], n
    assert r.run().returncode == 1
    assert r.calls() == ["hub", "brain", "ntfy"]
    said = (tmp_path / "cfg_ntfy").read_text()
    assert "The hub on the Mac Mini failed 3 checks" in said and TOKEN not in said
    [line] = (
        (r.data / "heartbeat" / "alerts").read_text().splitlines()
    )  # TASK-244: the hub counts it later
    assert line.split(" ", 1)[1] == "hub" and line.split(" ", 1)[0].isdigit()
    for _ in range(3):
        r.run()
        assert r.calls() == ["hub", "brain"]  # once per outage
    r.down("hub", False)
    assert r.run().returncode == 0 and r.calls() == ["hub", "brain", "ping"]
    r.down("brain")  # a new outage starts counting again, and brain alone is enough
    for _ in range(2):
        r.run()
        assert r.calls() == ["hub", "brain"]
    r.run()
    assert r.calls() == ["hub", "brain", "ntfy"]


BY_TURNS = "The hub and the Brain on the Mac Mini failed by turns, 3 checks in a row"


def _only(r: Rig, who: str | None) -> None:
    """From now on just `who` is down (None: both are well)."""
    for name in ("hub", "brain"):
        f = r.tmp / f"down_{name}"
        f.write_text("") if name == who else f.unlink(missing_ok=True)


@pytest.mark.parametrize("full_disk", [False, True])
def test_hub_and_brain_failing_by_turns_are_told_once_and_truthfully(tmp_path, full_disk):
    """Two failures of the hub and one of the Brain are not three of either: neither is named, and it is not kept quiet."""
    r = Rig(tmp_path)
    r.run()
    if full_disk:  # only the time of a file can still be set
        (r.data / "heartbeat" / "fails.turns").unlink()
        (r.data / "heartbeat" / "fails.turns").mkdir()
    for _ in range(2):  # the next outage is told anew
        for who in ("hub", "brain"):
            _only(r, who)
            r.run()
            assert "ntfy" not in r.calls()
        _only(r, "hub")
        r.run()
        assert r.calls().count("ntfy") == 1
        assert BY_TURNS in (tmp_path / "cfg_ntfy").read_text().splitlines()[-1]
        for who in (
            "brain",
            "hub",
            "brain",
            "brain",
            "brain",
            "brain",
        ):  # then three of one: the same outage
            _only(r, who)
            r.run()
            assert "ntfy" not in r.calls()
        _only(r, None)
        assert r.run().returncode == 0
        r.calls()


def test_by_turns_is_told_while_the_off_site_alarm_is_armed(tmp_path):
    r = Rig(tmp_path)
    (tmp_path / "readyz").write_text(readyz(ARMED))
    r.run(HUB_DEADMAN="on")
    told = []
    for who in ("hub", "brain", "hub", "brain"):
        _only(r, who)
        r.run(HUB_DEADMAN="on")
        told.append(r.calls().count("ntfy"))
    assert told == [0, 0, 0, 1]  # a run in which the hub failed is still left to its alarm
    assert "failed by turns, 4 checks in a row" in (tmp_path / "cfg_ntfy").read_text()


def test_a_hub_that_was_down_long_and_one_failure_of_the_brain_are_not_by_turns(tmp_path):
    r = Rig(tmp_path)
    (tmp_path / "readyz").write_text(readyz(ARMED))
    r.run(HUB_DEADMAN="on")
    (tmp_path / "readyz").unlink()
    _only(r, "hub")
    for _ in range(6):
        r.run(HUB_DEADMAN="on")
    _only(r, "brain")
    (tmp_path / "readyz").write_text(readyz(ARMED))
    for _ in range(2):
        r.run(HUB_DEADMAN="on")
    assert "ntfy" not in r.calls()


def test_by_turns_for_two_hours_is_said_so_the_second_time_too(tmp_path):
    r = Rig(tmp_path)
    on = {"HUB_HEARTBEAT_AGAIN": "on", "HEARTBEAT_HOUR": "14"}
    for who in ("hub", "brain", "hub"):
        _only(r, who)
        r.run(**on)
    r.calls()
    _failed(r, 119)
    _only(r, "brain")
    r.run(**on)
    assert r.calls().count("ntfy") == 1
    assert "have failed by turns for 2 hours" in (tmp_path / "cfg_ntfy").read_text()


def test_three_failures_of_each_are_told_and_the_next_outage_anew(tmp_path):
    r = Rig(tmp_path)
    r.run()
    for _ in range(2):
        r.down("hub")
        r.down("brain")
        for _ in range(5):
            r.run()
        assert r.calls().count("ntfy") == 1
        assert (
            "The hub and brain on the Mac Mini failed 3 checks"
            in (tmp_path / "cfg_ntfy").read_text()
        )
        r.down("hub", False)
        r.down("brain", False)
        assert r.run().returncode == 0
        r.calls()


@pytest.mark.parametrize("full_disk", [False, True])
def test_a_fault_counted_before_each_had_its_own_count_is_not_lost(tmp_path, full_disk):
    r = Rig(tmp_path)
    r.run()
    state = r.data / "heartbeat"
    for own in (".hub", ".brain"):  # as the version before left it: only the one count
        (state / f"fails{own}").unlink(missing_ok=True)
        (state / f"count{own}").unlink(missing_ok=True)
        if full_disk:  # nothing new can be written there
            (state / f"fails{own}").mkdir()
    _failed(r, 2)
    r.down("brain")
    r.run()
    assert r.calls().count("ntfy") == 1
    assert "The brain on the Mac Mini failed 3 checks" in (tmp_path / "cfg_ntfy").read_text()


def readyz(says: str, status: str = "ready") -> str:
    """The bytes the hub really answers with: its own route, its own words."""
    from fastapi.testclient import TestClient

    from hub import alive
    from hub.app import create_app
    from hub.config import Settings

    app = create_app(Settings(_env_file=None, db_path=":memory:"))  # type: ignore[call-arg]
    app.state.alive, app.state.deadman = alive.Alive(), SimpleNamespace(says=says)
    if status != "ready":
        app.state.alive.add("doorbells", 60).ended = True
    return TestClient(app).get("/readyz").text


ARMED = "off-site alarm on: rings at 14:35 unless the hub moves it"


@pytest.mark.parametrize(
    "last_said,now_says,told_here",
    [
        (ARMED, None, False),  # gone: the message held at ntfy rings
        ("off-site alarm paused until 19:00", None, False),  # planned work
        (ARMED, (ARMED, "not ready"), False),  # it names the part itself
        (ARMED, ("off-site alarm: rang, no all-clear yet", "not ready"), False),
        (ARMED, (ARMED, "ready"), True),  # it thinks that it is well, so its own alarm never rings
        ("no off-site alarm: the push service refuses (http_429)", None, True),
        ("no off-site alarm for now: the day's messages are used up, the next one rings at 18:35", None, True),
        (None, None, True),  # it never said so
    ],
)  # fmt: skip
def test_a_dead_hub_rings_once_the_heartbeat_leaves_it_to_the_off_site_alarm(tmp_path, last_said, now_says, told_here):  # fmt: skip
    r, says = Rig(tmp_path), tmp_path / "readyz"
    if last_said:
        says.write_text(readyz(last_said))
    assert r.run(HUB_DEADMAN="on").returncode == 0
    says.unlink(missing_ok=True)
    if now_says:
        says.write_text(readyz(*now_says))
    r.down("hub")
    r.down("brain")
    for _ in range(12):
        assert r.run(HUB_DEADMAN="on").returncode == 1
    assert r.calls().count("ntfy") == int(told_here)
    r.down("hub", False)  # the Brain has nobody else: it is told, now that the hub is back
    says.write_text(readyz(ARMED))
    r.run(HUB_DEADMAN="on")
    assert r.calls().count("ntfy") == int(not told_here)


def test_a_hub_that_is_about_to_name_the_fault_itself_is_given_the_time(tmp_path):
    """A locked database: the check fails after 3 minutes, the hub finds out after 5 to 6."""
    r, says = Rig(tmp_path), tmp_path / "readyz"
    says.write_text(readyz(ARMED))
    r.down("hub")
    for _ in range(6):
        r.run(HUB_DEADMAN="on")
    says.write_text(readyz("off-site alarm: rang, no all-clear yet", "not ready"))
    for _ in range(12):
        r.run(HUB_DEADMAN="on")
    assert "ntfy" not in r.calls()


def test_with_the_off_site_alarm_switched_off_again_the_heartbeat_tells_as_before(tmp_path):
    r = Rig(tmp_path)
    (tmp_path / "readyz").write_text(readyz(ARMED))
    r.run(HUB_DEADMAN="on")
    r.down("hub")
    for _ in range(3):
        r.run()
    assert r.calls().count("ntfy") == 1


def test_an_alert_that_could_not_be_sent_is_tried_again(tmp_path):
    r = Rig(tmp_path)
    r.down("hub")
    r.down("ntfy")
    for _ in range(3):
        r.run()
    assert r.calls().count("ntfy") == 1
    r.run()
    assert r.calls() == ["hub", "brain", "ntfy"]
    r.down("ntfy", False)
    r.run()
    r.run()
    assert r.calls().count("ntfy") == 1


def test_off_by_default_and_the_settings_come_from_prod_env_without_sourcing_it(tmp_path):
    r = Rig(tmp_path)
    got = r.run(HUB_HEARTBEAT_URL="", HUB_HEARTBEAT_NTFY="")
    assert got.returncode == 0 and r.calls() == []
    marker = tmp_path / "ran"
    (r.data / "prod.env").write_text(f'HUB_HEARTBEAT_URL="{PING}"\nX=$(touch {marker})\n')
    assert r.run(HUB_HEARTBEAT_URL="", HUB_HEARTBEAT_NTFY="").returncode == 0
    assert r.calls() == ["hub", "brain", "ping"] and not marker.exists()


def test_without_a_token_or_with_a_value_that_could_break_the_curl_config_it_refuses(tmp_path):
    r = Rig(tmp_path)
    got = r.run(HUB_HEARTBEAT_URL='https://hc.example/x"\noutput = "/tmp/x')
    assert got.returncode == 2 and r.calls() == []
    (tmp_path / "no_keychain").write_text("")
    got = r.run()
    assert got.returncode == 2 and r.calls() == [] and "agent-hub-heartbeat" in got.stderr


def test_the_installer_prints_by_default_and_the_job_runs_every_minute(tmp_path):
    out = subprocess.run(
        ["/bin/bash", str(ROOT / "integrations/launchd/install-heartbeat.sh")],
        env={**os.environ, "AGENTS_DIR": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert out.returncode == 0 and "agent-hub-heartbeat" in out.stdout
    assert list(tmp_path.iterdir()) == []
    plist = plistlib.loads(
        (ROOT / "integrations/launchd/com.agent-infra.heartbeat.plist").read_bytes()
    )
    assert plist["StartInterval"] == 60 and plist["RunAtLoad"] is True
    assert "KeepAlive" not in plist
    assert "EnvironmentVariables" in plist and set(plist["EnvironmentVariables"]) == {"PATH"}
    assert (ROOT / "scripts/heartbeat.sh").stat().st_mode & stat.S_IXUSR


def test_a_sentence_left_for_it_is_sent_once_also_while_the_hub_is_well(tmp_path):
    rig = Rig(tmp_path)
    box = rig.data / "run" / "say"
    box.mkdir(parents=True)
    (box / "database.txt").write_text('The hub\'s "database" is damaged.\nurl = "https://evil"\n')
    calls = lambda: (tmp_path / "calls").read_text().split().count("ntfy")  # noqa: E731
    assert rig.run().returncode == 0
    assert calls() == 1
    sent = (tmp_path / "cfg_ntfy").read_text()
    assert (
        'data = "The hub\'s database is damaged. url = https://evil "' in sent
    )  # one line, no quotes
    noted = (rig.data / "heartbeat" / "alerts").read_text().splitlines()
    assert len(noted) == 1 and attention._SAID.match(noted[0]), (
        noted
    )  # the hub reads what is written here
    assert noted[0].endswith(" say:database The hub's database is damaged. url = https://evil ")
    rig.run()
    assert calls() == 1  # once
    (box / "database.txt").write_text("The backup of 3:15 AM is whole.\n")
    rig.run()
    assert calls() == 2  # a new word
    (box / "database.txt").unlink()
    rig.run()
    (box / "database.txt").write_text("The backup of 3:15 AM is whole.\n")
    rig.run()
    assert calls() == 3  # taken back in between: a new fault


def _say(rig: Rig, name: str, text: str = "It does not answer.\n") -> None:
    box = rig.data / "run" / "say"
    box.mkdir(parents=True, exist_ok=True)
    (box / f"{name}.txt").write_text(text)


def _handed(rig: Rig) -> list[Path]:
    folder = rig.data / "heartbeat" / "tell"
    return sorted(folder.iterdir()) if folder.is_dir() else []


@pytest.mark.parametrize("name", ["keeper-librarian", "settings"])
def test_the_keepers_words_about_another_service_go_to_a_hub_that_is_ready(tmp_path, name):
    rig = Rig(tmp_path)
    (tmp_path / "readyz").write_text(readyz(ARMED))
    _say(rig, name)
    rig.run()
    rig.run()
    assert "ntfy" not in rig.calls()
    (one,) = _handed(rig)  # once
    assert attention._HANDED.match(one.name) and one.name.endswith(f".{name}")
    assert one.read_text() == "It does not answer. \n"
    _say(rig, name, "It does not answer, and restarting did not help.\n")
    rig.run()
    assert "ntfy" not in rig.calls() and len(_handed(rig)) in (
        1,
        2,
    )  # two in one second share a name


def test_a_service_that_is_well_again_before_the_hub_took_the_word_is_not_told_late(tmp_path):
    rig = Rig(tmp_path)
    (tmp_path / "readyz").write_text(readyz(ARMED))
    _say(rig, "keeper-librarian")
    _say(rig, "keeper-resources")
    rig.run()
    assert len(_handed(rig)) == 2
    (rig.data / "run" / "say" / "keeper-librarian.txt").unlink()
    rig.run()
    assert [f.name.partition(".")[2] for f in _handed(rig)] == ["keeper-resources"]


@pytest.mark.parametrize("name", ["keeper-hub", "keeper", "keeper-python", "database", "backup"])
def test_words_about_the_hub_its_data_and_the_keeper_itself_go_straight_out(tmp_path, name):
    rig = Rig(tmp_path)
    (tmp_path / "readyz").write_text(readyz(ARMED))
    _old(rig.data / "run" / "beats" / "keeper.json", 0)
    _say(rig, name)
    rig.run()
    assert rig.calls().count("ntfy") == (0 if name == "keeper" else 1) and _handed(rig) == []


@pytest.mark.parametrize("name", ["keeper-librarian", "settings"])
@pytest.mark.parametrize("says", [None, "not ready"])
def test_with_the_hub_away_or_not_ready_they_go_straight_out_once(tmp_path, says, name):
    rig = Rig(tmp_path)
    if says:
        (tmp_path / "readyz").write_text(readyz(ARMED, says))
    _say(rig, name)
    rig.run()
    rig.run()
    assert rig.calls().count("ntfy") == 1 and _handed(rig) == []


def test_what_the_hub_does_not_take_goes_straight_out_once_with_the_same_name(tmp_path):
    rig = Rig(tmp_path)
    (tmp_path / "readyz").write_text(readyz(ARMED))
    _say(rig, "keeper-librarian")
    rig.run()
    (one,) = _handed(rig)
    at = int(time.time()) - 901
    one.rename(one.with_name(f"{at}.keeper-librarian"))
    (tmp_path / "down_ntfy").write_text("")
    rig.run()
    assert len(_handed(rig)) == 1  # not sent: kept
    (tmp_path / "down_ntfy").unlink()
    rig.calls()
    rig.run()
    rig.run()
    assert rig.calls().count("ntfy") == 1 and _handed(rig) == []
    noted = (rig.data / "heartbeat" / "alerts").read_text().splitlines()
    assert len(noted) == 1 and noted[0].startswith(f"{at} say:keeper-librarian ")
    assert attention._SAID.match(noted[0])


def test_with_a_full_disk_a_dead_hub_is_still_told_once_per_outage(tmp_path):
    rig = Rig(tmp_path)
    rig.run()  # well, and there is room: what is needed later is there
    state = rig.data / "heartbeat"
    (state / "fails").unlink()
    (
        state / "fails"
    ).mkdir()  # as on a full disk: it cannot be written; the time of a file can still be set

    def outage() -> int:
        rig.calls()
        rig.down("hub")
        for _ in range(6):
            rig.run()
            if (state / "alerted").is_file():  # it could not have been written there
                (state / "alerted").unlink()
        told = rig.calls().count("ntfy")
        rig.down("hub", False)
        rig.run()
        return told

    assert outage() == 1
    assert outage() == 1  # the next outage is a new one
    rig.down("hub")
    rig.run()
    rig.run()
    assert rig.calls().count("ntfy") == 0  # two are not three


@pytest.mark.parametrize("hub", ["down", "well"])
def test_files_that_open_but_take_no_words_change_no_answer(tmp_path, hub):
    """A disk that is full to the last byte: a file can still be made, nothing can be put in it, the program's own log included.
    macOS' bash then adds the lost words to the next answer it reads. The limit here does the same to every write, for real."""
    rig = Rig(tmp_path)
    rig.run(HUB_HEARTBEAT_AGAIN="on")
    calls = tmp_path / "rang"
    calls.mkdir()
    down = tmp_path / "down_hub"
    (rig.bin / "curl").write_text(f"""#!/bin/bash
cfg="$(cat)"  # a folder for each call: a file could not be written
case "$cfg" in *ntfy.example*) mkdir "{calls}/ntfy.$$" ;; *hc.example*) mkdir "{calls}/ping.$$" ;; esac
case "$cfg" in *8700*) [ -e "{down}" ] && code=503 ;; esac
printf "${{code:-200}}"
""")
    rig.bin.joinpath("curl").chmod(0o755)
    inner = (
        f"trap '' XFSZ; ulimit -f 0; exec /bin/bash {ROOT}/scripts/heartbeat.sh 2>>{tmp_path}/log"
    )

    _say(rig, "backup", "The hub's backup has failed twice in a row.\n")  # waits all along

    def rings(runs: int, minute: str = "30") -> list[str]:
        for d in calls.iterdir():
            d.rmdir()
        env = {k: v for k, v in os.environ.items() if not k.startswith("HUB_")}
        env |= {"CURL": str(rig.bin / "curl"), "SECURITY": str(rig.bin / "security"), "MEMORY_PRESSURE": str(rig.bin / "memory_pressure"),
                "AGENT_INFRA_DATA": str(rig.data), "HUB_HEARTBEAT_URL": PING, "HUB_HEARTBEAT_NTFY": NTFY,
                "HUB_HEARTBEAT_AGAIN": "on", "HEARTBEAT_HOUR": "12", "HEARTBEAT_MINUTE": minute}  # fmt: skip
        for _ in range(runs):
            subprocess.run(["/bin/bash", "-c", inner], env=env, timeout=30)
        return sorted(d.name.split(".")[0] for d in calls.iterdir())

    if hub == "well":
        assert rings(5) == ["ping"] * 5
        assert rings(1, "00") == ["ntfy", "ping"]  # the sentence, once an hour
        assert rings(3, "01") == ["ping"] * 3
        return
    for _ in range(2):  # each outage once
        down.mkdir()
        assert rings(7) == ["ntfy"]
        at = time.mktime((2000, 1, 1, 1, 58, 0, 0, 0, -1))
        os.utime(rig.data / "heartbeat" / "count", (at, at))
        assert rings(5) == ["ntfy"]  # after two hours the second, and the first not again
        down.rmdir()
        assert rings(1) == ["ping"]


def test_more_than_a_day_of_failed_checks_is_counted_right_while_there_is_room(tmp_path):
    rig = Rig(tmp_path)
    rig.down("hub")
    rig.down("ntfy")
    rig.run()
    at = time.mktime((2000, 1, 1, 23, 59, 0, 0, 0, -1))
    for own in ("", ".hub"):
        (rig.data / "heartbeat" / f"fails{own}").write_text("1500\n")
        os.utime(rig.data / "heartbeat" / f"count{own}", (at, at))
    rig.down("ntfy", False)
    rig.run()
    assert "failed 1501 checks in a row" in (tmp_path / "cfg_ntfy").read_text()


def _failed(rig: Rig, n: int) -> None:
    """As after n failed checks in a row (`fails` is a folder when the disk is full)."""
    at = time.mktime((2000, 1, 1, n // 60, n % 60, 0, 0, 0, -1))
    if not (rig.data / "heartbeat" / "fails").is_dir():
        (rig.data / "heartbeat" / "fails").write_text(f"{n}\n")
    os.utime(rig.data / "heartbeat" / "count", (at, at))


@pytest.mark.parametrize("first", ["heartbeat", "off-site alarm"])
@pytest.mark.parametrize("full_disk", [False, True])
def test_still_down_after_two_hours_rings_a_second_and_last_time(tmp_path, first, full_disk):
    rig = Rig(tmp_path)
    on = {"HUB_HEARTBEAT_AGAIN": "on", "HEARTBEAT_HOUR": "14"}
    if first == "off-site alarm":
        on["HUB_DEADMAN"] = "on"
        (tmp_path / "readyz").write_text(readyz("off-site alarm armed"))
    rig.run(**on)
    (tmp_path / "readyz").unlink(missing_ok=True)
    state = rig.data / "heartbeat"
    rig.down("hub")
    for _ in range(4):
        rig.run(**on)
    assert rig.calls().count("ntfy") == (first == "heartbeat")
    _failed(rig, 118)
    if full_disk:  # only the time of a file can still be set
        (state / "fails").unlink()
        (state / "fails").mkdir()
    rig.run(**on)
    assert rig.calls().count("ntfy") == 0  # 119
    for _ in range(3):
        rig.run(**on)
    assert rig.calls().count("ntfy") == 1
    assert "has not answered for 2 hours" in (tmp_path / "cfg_ntfy").read_text()
    _failed(rig, 600)
    rig.run(**on)
    assert rig.calls().count("ntfy") == 0  # the last one
    rig.down("hub", False)
    rig.run(**on)
    rig.down("hub")
    rig.run(**on)
    _failed(rig, 130)
    rig.calls()
    rig.run(**on)
    assert "ntfy" in rig.calls()  # the next outage has its own


def test_the_second_ring_waits_for_the_morning_and_is_off_by_default(tmp_path):
    rig = Rig(tmp_path)
    rig.run()
    rig.down("hub")
    for _ in range(3):
        rig.run()
    _failed(rig, 300)
    rig.calls()
    for hour in ("23", "00", "06"):
        rig.run(HUB_HEARTBEAT_AGAIN="on", HEARTBEAT_HOUR=hour)
    rig.run(HEARTBEAT_HOUR="12")  # not switched on
    assert rig.calls().count("ntfy") == 0
    rig.down("ntfy")
    rig.run(
        HUB_HEARTBEAT_AGAIN="on", HEARTBEAT_HOUR="07"
    )  # could not be sent: again at the next run
    rig.down("ntfy", False)
    rig.calls()
    for _ in range(2):
        rig.run(HUB_HEARTBEAT_AGAIN="on", HEARTBEAT_HOUR="07")
    assert rig.calls().count("ntfy") == 1
    assert "has not answered for 5 hours" in (tmp_path / "cfg_ntfy").read_text()


def test_with_a_full_disk_a_sentence_goes_out_once_an_hour_and_not_every_minute(tmp_path):
    rig = Rig(tmp_path)
    _say(rig, "backup", "The hub's backup has failed twice in a row.\n")
    state = rig.data / "heartbeat"
    (state / "said-backup").mkdir(parents=True)  # as on a full disk: it cannot be written down
    for minute in ("58", "59", "00", "01", "02"):
        rig.run(HEARTBEAT_MINUTE=minute)
    assert rig.calls().count("ntfy") == 1
    shutil.rmtree(state / "said-backup")
    rig.run(HEARTBEAT_MINUTE="03")  # room again: sent, written down, and quiet
    rig.run(HEARTBEAT_MINUTE="04")
    assert rig.calls().count("ntfy") == 1


def test_what_was_sent_is_not_sent_again_when_it_cannot_be_written_down(tmp_path):
    rig = Rig(tmp_path)
    (tmp_path / "readyz").write_text(readyz(ARMED))
    _say(rig, "keeper-librarian")
    rig.run()
    (one,) = _handed(rig)
    one.rename(one.with_name(f"{int(time.time()) - 901}.keeper-librarian"))
    (rig.data / "heartbeat" / "alerts").mkdir()  # cannot be written, as on a full disk
    rig.calls()
    rig.run()
    rig.run()
    assert rig.calls().count("ntfy") == 1 and _handed(rig) == []


def test_a_sentence_that_cannot_be_sent_is_tried_again(tmp_path):
    rig = Rig(tmp_path)
    (rig.data / "run" / "say").mkdir(parents=True)
    (rig.data / "run" / "say" / "backup.txt").write_text(
        "The hub's backup has failed twice in a row.\n"
    )
    (tmp_path / "down_ntfy").write_text("")
    assert "could not be sent" in rig.run().stderr
    assert not (rig.data / "heartbeat" / "alerts").exists()  # nothing was sent: nothing to count
    (tmp_path / "down_ntfy").unlink()
    rig.run()
    rig.run()
    assert (tmp_path / "calls").read_text().split().count("ntfy") == 2


def _old(path: Path, seconds: float) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}")
    at = time.time() - seconds
    os.utime(path, (at, at))


def test_a_keeper_that_stopped_is_started_again_and_told_after_three(tmp_path):
    rig = Rig(tmp_path)
    asked = tmp_path / "asked"
    (rig.bin / "launchctl").write_text(f'#!/bin/sh\necho "$*" >> "{asked}"\n')
    (rig.bin / "launchctl").chmod(0o755)
    env = {"LAUNCHCTL": str(rig.bin / "launchctl")}
    beat = rig.data / "run" / "beats" / "keeper.json"
    rig.run(**env)  # none here
    _old(beat, 60)
    rig.run(**env)
    assert not asked.exists()
    _old(beat, 400)
    for n in (1, 2, 3):
        assert "ntfy" not in rig.calls()
        rig.run(**env)
        assert asked.read_text().splitlines() == [f"kickstart -k gui/{os.getuid()}/com.agent-infra.keeper"] * n  # fmt: skip
    assert rig.calls().count("ntfy") == 1 and "has stopped" in (tmp_path / "cfg_ntfy").read_text()
    rig.run(**env)
    assert "ntfy" not in rig.calls()  # once
    _old(beat, 0)
    rig.run(**env)
    assert not (rig.data / "run" / "say" / "keeper.txt").exists()


def test_it_watches_the_keeper_also_when_nothing_else_is_switched_on(tmp_path):
    rig = Rig(tmp_path)
    (rig.bin / "launchctl").write_text(f'#!/bin/sh\n: > "{tmp_path}/asked"\n')
    (rig.bin / "launchctl").chmod(0o755)
    _old(rig.data / "run" / "beats" / "keeper.json", 400)
    r = rig.run(LAUNCHCTL=str(rig.bin / "launchctl"), HUB_HEARTBEAT_URL="", HUB_HEARTBEAT_NTFY="")
    assert r.returncode == 0 and (tmp_path / "asked").exists() and rig.calls() == []


def test_a_keychain_that_does_not_answer_cannot_hold_it(tmp_path):
    rig = Rig(tmp_path)
    (rig.bin / "security").write_text("#!/bin/sh\nexec /bin/sleep 20\n")
    start = time.monotonic()
    r = rig.run(HEARTBEAT_KEYCHAIN_S="1")
    assert r.returncode == 2 and time.monotonic() - start < 8
    assert (rig.data / "heartbeat" / "beat").exists()  # it came to its end


@pytest.mark.parametrize("how", ["locked", "hangs"])
def test_a_keychain_that_falls_silent_does_not_silence_the_alarm(tmp_path, how):
    rig = Rig(tmp_path)
    (tmp_path / "readyz").write_text(readyz("no off-site alarm"))
    assert rig.run().returncode == 0  # it has worked here
    env = {"HEARTBEAT_KEYCHAIN_S": "1"}
    security = (rig.bin / "security").read_text()
    if how == "locked":
        (tmp_path / "no_keychain").write_text("")
    else:
        (rig.bin / "security").write_text("#!/bin/sh\nexec /bin/sleep 20\n")
    rig.calls()
    for _ in range(2):
        assert rig.run(**env).returncode == 0
    assert (
        rig.calls() == ["readyz", "brain", "ping"] * 2
    )  # no token is sent, and nobody is told yet
    say = rig.data / "run" / "say" / "keychain.txt"
    rig.run(**env)
    assert "The Keychain on the Mac Mini does not answer." in say.read_text()
    rig.run(**env)
    assert len(_handed(rig)) == 1  # a hub that is ready passes it on, under his quiet hours
    # the hub dies while the Keychain is still silent: told after three runs, as ever
    (tmp_path / "readyz").unlink()
    rig.calls()
    for _ in range(4):
        assert rig.run(**env).returncode == 1
    assert rig.calls().count("ntfy") == 1
    assert "The hub on the Mac Mini failed 3 checks" in (tmp_path / "cfg_ntfy").read_text()
    # it answers again: back to the real check, and the sentence is taken back
    (rig.bin / "security").write_text(security)
    (tmp_path / "no_keychain").unlink(missing_ok=True)
    (tmp_path / "readyz").write_text(readyz("no off-site alarm"))
    rig.calls()
    assert rig.run().returncode == 0
    assert "hub" in rig.calls() and not say.exists() and _handed(rig) == []


def _keepers(rig: Rig) -> Path:
    run = rig.data / "run"
    for name in ("good", "old"):
        (run / f"keeper.{name}").mkdir(parents=True)
        (run / f"keeper.{name}" / "keeper_run.py").write_text(name)
    (run / "keeper.unproven").write_text("")
    return run


def test_a_new_keeper_that_never_runs_is_replaced_by_the_one_before_once(tmp_path):
    rig = Rig(tmp_path)
    (rig.bin / "launchctl").write_text("#!/bin/sh\nexit 0\n")
    (rig.bin / "launchctl").chmod(0o755)
    env = {"LAUNCHCTL": str(rig.bin / "launchctl")}
    run = _keepers(rig)
    _old(run / "beats" / "keeper.json", 30)  # the sign of life of the one before
    for _ in range(3):
        rig.run(**env)
    assert (run / "keeper.good" / "keeper_run.py").read_text() == "good"
    rig.calls()
    rig.run(**env)
    assert (run / "keeper.good" / "keeper_run.py").read_text() == "old"
    assert (run / "keeper.bad" / "keeper_run.py").read_text() == "good"
    assert "ntfy" in rig.calls() and "one before it is back" in (tmp_path / "cfg_ntfy").read_text()
    for _ in range(5):
        rig.run(**env)
    assert (
        run / "keeper.good" / "keeper_run.py"
    ).read_text() == "old" and "ntfy" not in rig.calls()


def test_a_new_keeper_that_runs_stays_and_one_taken_out_is_left_alone(tmp_path):
    rig = Rig(tmp_path)
    run = _keepers(rig)
    for _ in range(5):  # no sign of life at all: the keeper was taken out on purpose
        rig.run()
    assert (run / "keeper.good" / "keeper_run.py").read_text() == "good"
    at = time.time() - 120
    os.utime(run / "keeper.unproven", (at, at))
    _old(run / "beats" / "keeper.json", 10)
    rig.run()
    assert not (run / "keeper.unproven").exists()
    _old(run / "beats" / "keeper.json", 200)
    for _ in range(5):
        rig.run()
    assert (run / "keeper.good" / "keeper_run.py").read_text() == "good"
