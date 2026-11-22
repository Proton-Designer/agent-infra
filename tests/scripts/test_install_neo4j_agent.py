"""integrations/launchd/install-neo4j-agent.sh with fake brew/launchctl/nc (TASK-052). The installer is never run live here."""

import os
import plistlib
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
INSTALL = ROOT / "integrations" / "launchd" / "install-neo4j-agent.sh"
PLIST = ROOT / "integrations" / "launchd" / "com.agent-infra.neo4j.plist"

FAKE_BREW = """#!/bin/sh
echo "brew $*" >> "$ST/log"
case "$1 $2 $3" in
  "services stop neo4j") [ -f "$ST/brew_stop_fails" ] || { rm -f "$ST/bolt" "$ST/loaded/sh.brew.neo4j" "$AGENTS_DIR/sh.brew.neo4j.plist"; } ;;
  "services start neo4j") touch "$ST/bolt"; : > "$AGENTS_DIR/sh.brew.neo4j.plist" ;;
esac
exit 0
"""
FAKE_LAUNCHCTL = """#!/bin/sh
echo "launchctl $*" >> "$ST/log"
mkdir -p "$ST/loaded"
case "$1" in
  print) [ -f "$ST/loaded/${2##*/}" ] ;;
  bootout) l="${2##*/}"; [ -f "$ST/loaded/$l" ] || exit 3; rm -f "$ST/loaded/$l"; [ "$l" = com.agent-infra.neo4j ] && rm -f "$ST/bolt"; exit 0 ;;
  bootstrap) b="$(basename "$3" .plist)"; : > "$ST/loaded/$b"; [ "$b" = com.agent-infra.neo4j ] && [ ! -f "$ST/bootstrap_dead" ] && touch "$ST/bolt"; exit 0 ;;
esac
"""
FAKE_NC = '#!/bin/sh\n[ -f "$ST/bolt" ]\n'


class Rig:
    def __init__(self, tmp: Path) -> None:
        self.st, self.home = tmp / "st", tmp / "home"
        self.agents = self.home / "LaunchAgents"
        self.bin, self.var, self.nbin = tmp / "bin", tmp / "var", tmp / "neo4j"
        for d in (self.st / "loaded", self.agents, self.bin, self.var):
            d.mkdir(parents=True)
        for name, body in (("brew", FAKE_BREW), ("launchctl", FAKE_LAUNCHCTL), ("nc", FAKE_NC)):
            (self.bin / name).write_text(body)
            (self.bin / name).chmod(0o755)
        self.nbin.write_text("#!/bin/sh\n")
        self.nbin.chmod(0o755)
        # today's state: brew's service is running, without KeepAlive
        (self.agents / "sh.brew.neo4j.plist").write_text("<plist/>")
        (self.st / "loaded" / "sh.brew.neo4j").write_text("")
        (self.st / "bolt").write_text("")

    def run(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        e = {
            **os.environ, "HOME": str(self.home), "ST": str(self.st), "AGENTS_DIR": str(self.agents),
            "BREW": str(self.bin / "brew"), "LAUNCHCTL": str(self.bin / "launchctl"), "NC": str(self.bin / "nc"),
            "NEO4J_BIN": str(self.nbin), "NEO4J_VAR": str(self.var), "WAIT_S": "1", "POLL_S": "0.1", **env,
        }  # fmt: skip
        return subprocess.run(
            ["bash", str(INSTALL), *args], env=e, capture_output=True, text=True, timeout=60
        )

    def log(self) -> list[str]:
        p = self.st / "log"
        return p.read_text().splitlines() if p.exists() else []


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


def test_the_plist_template_runs_neo4j_in_the_foreground_with_keepalive():
    d = plistlib.loads(
        PLIST.read_bytes()
        .replace(b"__NEO4J_BIN__", b"/x/neo4j")
        .replace(b"__NEO4J_VAR__", b"/v")
        .replace(b"__HOME__", b"/h")
    )
    assert d["Label"] == "com.agent-infra.neo4j" and d["ProgramArguments"] == [
        "/x/neo4j",
        "console",
    ]
    assert d["RunAtLoad"] is True and d["KeepAlive"] is True and d["ThrottleInterval"] == 10
    assert d["WorkingDirectory"] == "/v" and d["StandardOutPath"].endswith("agent-infra/neo4j.log")
    assert "Sockets" not in d  # binds nothing itself


def test_install_replaces_brews_service_with_ours_and_waits_for_bolt(rig):
    r = rig.run()
    assert r.returncode == 0, r.stdout + r.stderr
    log = rig.log()
    assert log.index("brew services stop neo4j") < next(
        i for i, ln in enumerate(log) if ln.startswith("launchctl bootstrap")
    )
    assert not (rig.agents / "sh.brew.neo4j.plist").exists()  # two Neo4js must never run
    d = plistlib.loads((rig.agents / "com.agent-infra.neo4j.plist").read_bytes())
    assert (
        d["KeepAlive"] is True
        and d["ProgramArguments"] == [str(rig.nbin), "console"]
        and d["WorkingDirectory"] == str(rig.var)
    )
    assert (rig.st / "loaded" / "com.agent-infra.neo4j").exists() and (rig.st / "bolt").exists()


def test_install_is_idempotent_second_run_touches_nothing(rig):
    assert rig.run().returncode == 0
    before = len(rig.log())
    r = rig.run()
    assert r.returncode == 0 and "nothing to do" in r.stdout
    assert not any(
        ln.startswith(("brew services", "launchctl bootstrap", "launchctl bootout"))
        for ln in rig.log()[before:]
    )


def test_install_refuses_to_start_ours_while_brews_neo4j_is_still_answering(rig):
    (rig.st / "brew_stop_fails").write_text("")  # brew's stop does nothing: bolt stays up
    r = rig.run()
    assert r.returncode == 1 and "still answers" in r.stderr
    assert not any(
        ln.startswith("launchctl bootstrap") for ln in rig.log()
    )  # a second Neo4j on the same store is never started


def test_install_fails_clearly_when_bolt_never_comes_up_and_when_the_binary_is_missing(rig):
    (rig.st / "bootstrap_dead").write_text("")
    r = rig.run()
    assert r.returncode == 1 and "did not answer" in r.stderr and "--uninstall" in r.stderr
    r = rig.run(NEO4J_BIN=str(rig.nbin) + "-missing")
    assert r.returncode == 1 and "neo4j binary not found" in r.stderr


def test_uninstall_hands_neo4j_back_to_brew(rig):
    assert rig.run().returncode == 0
    r = rig.run("--uninstall")
    assert r.returncode == 0, r.stdout + r.stderr
    assert not (rig.agents / "com.agent-infra.neo4j.plist").exists()
    assert "brew services start neo4j" in rig.log() and (rig.st / "bolt").exists()
