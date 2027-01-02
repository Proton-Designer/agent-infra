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
  "services stop neo4j") [ -f "$ST/brew_stop_fails" ] || { rm -f "$ST/bolt" "$ST/loaded/sh.brew.neo4j" "$AGENTS_DIR/sh.brew.neo4j.plist"; [ -f "$ST/jvm_linger" ] || rm -f "$ST/jvm"; } ;;
  "services start neo4j")
    if [ -f "$ST/jvm" ] && [ ! -f "$ST/bolt" ]; then echo "already running" >&2; exit 0; fi  # the outage: a start that sees the old JVM exits
    [ -f "$ST/brew_start_fails" ] && exit 0
    [ -f "$ST/brew_start_fails_once" ] && { rm -f "$ST/brew_start_fails_once"; exit 0; }
    touch "$ST/bolt" "$ST/jvm"; : > "$AGENTS_DIR/sh.brew.neo4j.plist" ;;
esac
exit 0
"""
FAKE_LAUNCHCTL = """#!/bin/sh
echo "launchctl $*" >> "$ST/log"
mkdir -p "$ST/loaded"
case "$1" in
  print) [ -f "$ST/loaded/${2##*/}" ] ;;
  bootout) l="${2##*/}"; [ -f "$ST/loaded/$l" ] || exit 3; rm -f "$ST/loaded/$l"; [ "$l" = com.agent-infra.neo4j ] && { rm -f "$ST/bolt"; [ -f "$ST/jvm_linger" ] || rm -f "$ST/jvm"; }; exit 0 ;;
  bootstrap)
    echo "bootstrap-saw-jvm=$([ -f "$ST/jvm" ] && echo 1 || echo 0)" >> "$ST/log"
    if [ -f "$ST/bootstrap_eio" ]; then n=$(cat "$ST/bootstrap_eio"); if [ "$n" -gt 0 ]; then echo $((n-1)) > "$ST/bootstrap_eio"; echo "Bootstrap failed: 5: Input/output error" >&2; exit 5; fi; fi
    b="$(basename "$3" .plist)"; : > "$ST/loaded/$b"; [ "$b" = com.agent-infra.neo4j ] && [ ! -f "$ST/bootstrap_dead" ] && touch "$ST/bolt" "$ST/jvm"; exit 0 ;;
esac
"""
FAKE_NC = '#!/bin/sh\n[ -f "$ST/bolt" ]\n'
# the JVM outlives bolt: $ST/jvm_linger holds N = how many pgrep calls still see it after the stop; the file is the JVM.
FAKE_PGREP = """#!/bin/sh
[ -f "$ST/jvm" ] || exit 1
if [ -f "$ST/jvm_linger" ]; then
  n=$(cat "$ST/jvm_linger"); if [ "$n" -le 0 ]; then rm -f "$ST/jvm" "$ST/jvm_linger"; exit 1; fi; echo $((n-1)) > "$ST/jvm_linger"
fi
exit 0
"""
FAKE_LSOF = '#!/bin/sh\ncat "$ST/lsof" 2>/dev/null\n'


class Rig:
    def __init__(self, tmp: Path) -> None:
        self.st, self.home = tmp / "st", tmp / "home"
        self.agents = self.home / "LaunchAgents"
        self.bin, self.var, self.nbin = tmp / "bin", tmp / "var", tmp / "neo4j"
        for d in (self.st / "loaded", self.agents, self.bin, self.var):
            d.mkdir(parents=True)
        for name, body in (
            ("brew", FAKE_BREW),
            ("launchctl", FAKE_LAUNCHCTL),
            ("nc", FAKE_NC),
            ("pgrep", FAKE_PGREP),
            ("lsof", FAKE_LSOF),
        ):
            (self.bin / name).write_text(body)
            (self.bin / name).chmod(0o755)
        self.nbin.write_text("#!/bin/sh\n")
        self.nbin.chmod(0o755)
        # today's state: brew's service is running, without KeepAlive
        (self.agents / "sh.brew.neo4j.plist").write_text("<plist/>")
        (self.st / "loaded" / "sh.brew.neo4j").write_text("")
        (self.st / "bolt").write_text("")
        (self.st / "jvm").write_text("")
        self.set_lsof("127.0.0.1:7687", "127.0.0.1:7474")

    def set_lsof(self, *names: str) -> None:
        (self.st / "lsof").write_text(
            "COMMAND PID USER FD TYPE DEVICE SIZE/OFF NODE NAME\n"
            + "".join(f"java 1 u 4u IPv6 0x1 0t0 TCP {n} (LISTEN)\n" for n in names)
        )

    def run(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        e = {
            **os.environ, "HOME": str(self.home), "ST": str(self.st), "AGENTS_DIR": str(self.agents),
            "BREW": str(self.bin / "brew"), "LAUNCHCTL": str(self.bin / "launchctl"), "NC": str(self.bin / "nc"),
            "PGREP": str(self.bin / "pgrep"), "LSOF": str(self.bin / "lsof"),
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


@pytest.mark.guard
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


# ---------------------------------------------------------------- TASK-052b
def bootstrap_lines(rig):
    return [ln for ln in rig.log() if ln.startswith("bootstrap-saw-jvm=")]


def test_install_waits_for_the_old_jvm_to_exit_not_just_for_bolt_to_go_quiet(rig):
    (rig.st / "jvm_linger").write_text("6")  # bolt is quiet at once, the JVM lingers for 6 polls
    r = rig.run(WAIT_S="10")
    assert r.returncode == 0, r.stdout + r.stderr
    assert bootstrap_lines(rig) == [
        "bootstrap-saw-jvm=0"
    ]  # ours started only after the old JVM was gone


def test_install_refuses_to_bootstrap_while_a_neo4j_jvm_is_still_alive(rig):
    (rig.st / "jvm_linger").write_text("999")
    r = rig.run(WAIT_S="1")
    assert r.returncode == 1 and "still answers" in r.stderr
    assert bootstrap_lines(rig) == [] and not any(
        ln.startswith("launchctl bootstrap") for ln in rig.log()
    )


def test_reinstall_over_our_running_agent_waits_for_its_jvm_before_bootstrap(rig):
    assert rig.run().returncode == 0
    plist = rig.agents / "com.agent-infra.neo4j.plist"
    plist.write_text(
        plist.read_text() + "<!-- changed -->"
    )  # force a re-install over the running agent
    (rig.st / "jvm_linger").write_text("4")
    r = rig.run(WAIT_S="10")
    assert r.returncode == 0, r.stdout + r.stderr
    assert bootstrap_lines(rig)[-1] == "bootstrap-saw-jvm=0"


def test_uninstall_waits_for_the_jvm_and_retries_brew_start_once(rig):
    assert rig.run().returncode == 0
    (rig.st / "jvm_linger").write_text("5")
    (rig.st / "brew_start_fails_once").write_text("")
    r = rig.run("--uninstall", WAIT_S="3")
    assert r.returncode == 0, r.stdout + r.stderr
    assert rig.log().count("brew services start neo4j") == 2 and (rig.st / "bolt").exists()


def test_uninstall_without_the_jvm_wait_the_outage_shape_leaves_neo4j_down_loudly(rig):
    """Positive control for S1: brew's start that sees the old JVM exits, and a lingering JVM that never leaves is reported."""
    assert rig.run().returncode == 0
    (rig.st / "jvm_linger").write_text("999")
    r = rig.run("--uninstall", WAIT_S="1")
    assert r.returncode == 1 and "still answers" in r.stderr
    assert "brew services start neo4j" not in rig.log()  # never started brew over a live JVM
    (rig.st / "jvm_linger").unlink()
    (rig.st / "brew_start_fails").write_text("")
    (rig.st / "jvm").unlink()
    r = rig.run("--uninstall", WAIT_S="1")
    assert (
        r.returncode == 1
        and "Neo4j is DOWN" in r.stderr
        and rig.log().count("brew services start neo4j") == 2
    )


@pytest.mark.parametrize("bad", ["*:7687", "0.0.0.0:7474", "[::]:7687", "192.168.1.5:7687"])
def test_install_fails_loud_when_neo4j_listens_beyond_loopback(rig, bad):
    (rig.st / "lsof").write_text(
        f"x\njava 1 u 4u IPv6 0x1 0t0 TCP 127.0.0.1:7687 (LISTEN)\njava 1 u 5u IPv6 0x2 0t0 TCP {bad} (LISTEN)\n"
    )
    r = rig.run()
    assert r.returncode == 1 and "listens beyond 127.0.0.1" in r.stderr and bad in r.stderr


def test_bind_check_runs_on_the_noop_path_and_after_uninstall_and_passes_for_ipv6_loopback(rig):
    rig.set_lsof("[::1]:7687", "127.0.0.1:7474")
    assert rig.run().returncode == 0  # positive control: loopback in both families passes
    rig.set_lsof("*:7687")
    r = rig.run()  # second run takes the no-op path: still checks
    assert r.returncode == 1 and "listens beyond" in r.stderr and "nothing to do" not in r.stdout
    r = rig.run("--uninstall")
    assert r.returncode == 1 and "listens beyond" in r.stderr


def test_bootstrap_is_retried_after_an_input_output_error(rig):
    (rig.st / "bootstrap_eio").write_text("2")
    r = rig.run()
    assert r.returncode == 0, r.stdout + r.stderr
    assert len(bootstrap_lines(rig)) == 3
    (rig.st / "bootstrap_eio").write_text("9")
    (rig.st / "loaded" / "com.agent-infra.neo4j").unlink()
    r = rig.run()
    assert r.returncode == 1 and "bootstrap of com.agent-infra.neo4j failed 3 times" in r.stderr


def test_paths_with_sed_special_characters_render_a_valid_plist(rig, tmp_path):
    odd = tmp_path / "v|a&r<x>"
    odd.mkdir()
    r = rig.run(NEO4J_VAR=str(odd))
    assert r.returncode == 0, r.stdout + r.stderr
    d = plistlib.loads((rig.agents / "com.agent-infra.neo4j.plist").read_bytes())
    assert d["WorkingDirectory"] == str(odd)
