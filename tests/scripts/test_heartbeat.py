"""scripts/heartbeat.sh + install-heartbeat.sh (TASK-238) with a fake curl, security and memory_pressure only: nothing leaves
the machine, nothing touches a real LaunchAgents dir or Keychain."""

from __future__ import annotations

import os
import plistlib
import stat
import subprocess
from pathlib import Path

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
case "$url" in *8700*) name=hub ;; *8710*) name=brain ;; *hc.example*) name=ping ;; *ntfy.example*) name=ntfy ;; *) name=other ;; esac
printf '%s\\n' "$name" >>"{tmp}/calls"
printf '%s\\n' "$cfg" >>"{tmp}/cfg_$name"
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
