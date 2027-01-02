"""scripts/setup-macbook.sh end to end in a temp HOME with fake security / claude / tailscale / curl / uv / launchctl on PATH
(TASK-090): the first thing Ayman runs on the MacBook. --dry-run changes nothing; a real run keeps the tokens in the (fake)
Keychain only and never prints them or puts them on a command line (except `claude mcp add --header`, which Claude itself needs);
a second run changes nothing; a missing prerequisite or a rejected token fails with a message that says what to do."""

from __future__ import annotations

import os
import pty
import select
import subprocess
import time
from pathlib import Path

import pytest

from tests.scripts import fake_launchctl

ROOT = Path(__file__).resolve().parents[2]
SETUP = ROOT / "scripts" / "setup-macbook.sh"
LAUNCHER = "goodlauncher0123456789abcdef"  # the fake hub accepts tokens that start with "good"
NODE = "goodnode0123456789abcdef"
BAD = "badtoken0123456789abcdef"

FAKE_SECURITY = """#!/bin/bash
# a fake Keychain: one file per service in $ST/keychain; the log keeps argv only (never a secret)
echo "security $*" >> "$ST/security.log"
store="$ST/keychain"; mkdir -p "$store"
case "$1" in
  find-generic-password)
    svc=""; want=0
    while [ $# -gt 0 ]; do case "$1" in -s) svc="$2"; shift ;; -w) want=1 ;; esac; shift; done
    [ -f "$store/$svc" ] || exit 44
    [ "$want" = 1 ] && cat "$store/$svc"; exit 0 ;;
  -i)
    while read -r cmd a1 a2 a3 a4 a5 a6 a7 a8 a9; do
      echo "security-i $cmd (stdin)" >> "$ST/security.log"
      [ "$cmd" = add-generic-password ] || continue
      svc=""; tok=""; set -- $a1 $a2 $a3 $a4 $a5 $a6 $a7 $a8 $a9
      while [ $# -gt 0 ]; do case "$1" in -s) svc="$2"; shift ;; -w) tok="$2"; shift ;; esac; shift; done
      [ -f "$ST/keychain_locked" ] && exit 36
      printf '%s' "$tok" > "$store/$svc"
    done; exit 0 ;;
  add-generic-password) echo "ARGV-ADD $*" >> "$ST/security.log"; exit 0 ;;
esac
exit 0
"""
FAKE_CURL = """#!/bin/bash
echo "curl $*" >> "$ST/curl.log"
url=""; cfg=0
while [ $# -gt 0 ]; do case "$1" in -K) cfg=1 ;; http*) url="$1" ;; esac; shift; done
tok=""; [ "$cfg" = 1 ] && tok="$(sed -n 's/.*Bearer \\(.*\\)"/\\1/p')"
case "$url" in
  */healthz) cat "$ST/health" 2>/dev/null || printf 200 ;;
  */v1/agents) [ -f "$ST/hub_down" ] && { printf 000; exit 7; }; case "$tok" in good*) printf 200 ;; *) printf 401 ;; esac ;;
  *) printf 404 ;;
esac
"""
FAKE_CLAUDE = """#!/bin/bash
echo "claude $*" >> "$ST/claude.log"
case "$1 $2 $3" in
  "plugin marketplace list") if [ -f "$ST/market" ]; then echo "  agent-infra"; seq 1 200000; exit $?; fi; exit 0 ;;  # like a real CLI: a broken pipe is a non-zero exit
  "plugin marketplace add") : > "$ST/market"; exit 0 ;;
  "plugin list "*|"plugin list") [ -f "$ST/plugin" ] && echo "agent-hub@agent-infra"; exit 0 ;;
  "plugin install agent-hub@agent-infra") : > "$ST/plugin"; exit 0 ;;
  "mcp get brain") [ -f "$ST/brain" ]; exit $? ;;
  "mcp add --transport") : > "$ST/brain"; exit 0 ;;
esac
exit 0
"""


class Rig:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.st, self.bin, self.home = tmp / "st", tmp / "bin", tmp / "home"
        for d in (self.st, self.bin, self.home):
            d.mkdir()
        self.zshenv = tmp / "zshenv"
        self.log = tmp / "lclog"
        self.plist = self.home / "Library" / "LaunchAgents" / "com.agent-infra.hub-node.plist"
        for name, body in (
            ("security", FAKE_SECURITY),
            ("curl", FAKE_CURL),
            ("claude", FAKE_CLAUDE),
        ):
            self.tool(name, body)
        self.tool("tailscale", '#!/bin/sh\n[ -f "$ST/ts_down" ] && exit 1\nexit 0\n')
        self.tool("uv", "#!/bin/sh\nexit 0\n")
        fake_launchctl.install(self.bin / "launchctl", self.st / "lc", self.log)

    def tool(self, name: str, body: str) -> None:
        p = self.bin / name
        p.write_text(body)
        p.chmod(0o755)

    def env(self, **kw: str) -> dict[str, str]:
        e = {
            **os.environ, "HOME": str(self.home), "ST": str(self.st), "PATH": f"{self.bin}:/usr/bin:/bin",
            "ZSHENV_FILE": str(self.zshenv), "LAUNCHCTL": str(self.bin / "launchctl"), "RESOLVER_SHELL": "sh -c",
            "CLAUDE_BIN": str(self.bin / "claude"), "UV_BIN": str(self.bin / "uv"), "RESOLVE_DIRS": str(self.bin),
            "LAUNCHD_POLL_S": "0", "LAUNCHD_VERIFY_S": "0", "LAUNCHD_GONE_S": "2", **kw,
        }  # fmt: skip
        e.pop("HUB_MACHINE", None)
        e.pop("CLAUDE_CONFIG_DIR", None)  # never the real account's settings
        e.update({k: v for k, v in kw.items()})
        return e

    def run(
        self, *args: str, tokens: list[str] | None = None, **kw: str
    ) -> subprocess.CompletedProcess[str]:
        """tokens=None: no terminal on stdin; a list: a pty, each token typed at its hidden prompt."""
        e = self.env(**kw)
        cmd = ["bash", str(SETUP), *args]
        if tokens is None:
            return subprocess.run(
                cmd, env=e, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL
            )
        master, slave = pty.openpty()
        proc = subprocess.Popen(
            cmd, env=e, stdin=slave, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )
        os.close(slave)
        out, err, queue = "", "", list(tokens)
        deadline = time.monotonic() + 120
        assert proc.stdout and proc.stderr
        while proc.poll() is None and time.monotonic() < deadline:
            r, _, _ = select.select([proc.stdout, proc.stderr], [], [], 0.2)
            for f in r:
                chunk = os.read(f.fileno(), 65536).decode()
                if f is proc.stdout:
                    out += chunk
                else:
                    err += chunk
                    while queue and err.count("Paste the token") > len(tokens) - len(queue):
                        time.sleep(
                            0.5
                        )  # bash flushes the tty input when `read -s` switches echo off: typing during that is lost
                        os.write(master, (queue.pop(0) + "\n").encode())
        o2, e2 = proc.communicate(timeout=30)
        os.close(master)
        return subprocess.CompletedProcess(cmd, proc.returncode, out + o2, err + e2)

    def keychain(self) -> dict[str, str]:
        d = self.st / "keychain"
        return {p.name: p.read_text() for p in d.iterdir()} if d.exists() else {}

    def lines(self, name: str) -> list[str]:
        f = self.st / name
        return f.read_text().splitlines() if f.exists() else []

    def tree(self) -> set[str]:
        return {str(p.relative_to(self.home)) for p in self.home.rglob("*")}


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    return Rig(tmp_path)


def full_run(rig: Rig, *args: str) -> subprocess.CompletedProcess[str]:
    return rig.run(*args, tokens=[LAUNCHER, NODE])


# ---------------------------------------------------------------- dry run
def test_dry_run_changes_nothing(rig):
    r = rig.run("--dry-run")
    assert r.returncode == 0, r.stdout + r.stderr
    assert (
        "[dry-run]" in r.stdout and "scripts/prod.sh hub agent create launcher-macbook" in r.stdout
    )
    assert (
        rig.keychain() == {} and not rig.zshenv.exists() and rig.tree() == set()
    )  # no Keychain, no files, no plist
    assert not any(
        "add" in x or "install" in x
        for x in rig.lines("claude.log")
        if "list" not in x and "get" not in x
    )
    assert not any(" add-generic" in x or "security-i" in x for x in rig.lines("security.log"))
    assert not rig.log.exists()  # launchctl never called


# ---------------------------------------------------------------- a real first run
def test_first_run_stores_tokens_only_in_the_keychain_and_never_shows_them(rig):
    r = full_run(rig)
    assert r.returncode == 0, r.stdout + r.stderr
    assert rig.keychain() == {"agent-hub-launcher": LAUNCHER, "agent-hub-node": NODE}
    assert (
        "stored  Keychain agent-hub-launcher/macbook (checked against the hub: accepted)"
        in r.stdout
    )
    # the tokens are nowhere on screen, in argv logs, in the shell env file, in the plist or anywhere under HOME
    blob = (
        r.stdout
        + r.stderr
        + (rig.st / "security.log").read_text()
        + (rig.st / "curl.log").read_text()
    )
    assert LAUNCHER not in blob and NODE not in blob
    assert not any(
        " -w " in x and "add-generic" in x for x in rig.lines("security.log")
    )  # added through `security -i` stdin
    assert LAUNCHER not in rig.zshenv.read_text() and NODE not in rig.zshenv.read_text()
    for f in rig.home.rglob("*"):
        if f.is_file():
            assert LAUNCHER not in f.read_text(errors="ignore") and NODE not in f.read_text(
                errors="ignore"
            ), f
    # what it wrote
    z = rig.zshenv.read_text()
    assert (
        'export HUB_URL="https://mini.tail497910.ts.net:8443"' in z
        and 'export HUB_MACHINE="macbook"' in z
        and f'export HUB_REPO="{ROOT}"' in z
    )
    assert rig.plist.exists() and "macbook" in rig.plist.read_text()
    c = rig.lines("claude.log")
    assert (
        any(x.startswith("claude plugin marketplace add") for x in c)
        and "claude plugin install agent-hub@agent-infra" in c
    )
    mcp = next(x for x in c if x.startswith("claude mcp add"))
    assert (
        "https://mini.tail497910.ts.net:8443/brain/mcp" in mcp and "--header" in mcp
    )  # the one place the token must be an argument
    assert (
        len([x for x in rig.log.read_text().splitlines() if x.startswith("launchctl bootstrap")])
        == 1
    )
    assert "Done." in r.stdout
    # the tokens were checked against the hub with the header on stdin, never on the command line
    assert all("Bearer" not in x for x in rig.lines("curl.log"))


def test_a_second_run_changes_nothing(rig):
    assert full_run(rig).returncode == 0
    z1, p1 = rig.zshenv.read_text(), rig.plist.read_text()
    (rig.st / "security.log").unlink()
    (rig.st / "claude.log").unlink()
    r = rig.run(tokens=[])  # a terminal, but nothing may ask for a token
    assert r.returncode == 0, r.stdout + r.stderr
    assert rig.zshenv.read_text() == z1 and rig.plist.read_text() == p1
    assert (
        "already set" in r.stdout
        and "marketplace agent-infra" in r.stdout
        and "brain MCP already registered" in r.stdout
    )
    assert not any("security-i" in x or " add-generic" in x for x in rig.lines("security.log"))
    c = rig.lines("claude.log")
    assert not any(
        x.startswith(("claude plugin marketplace add", "claude plugin install", "claude mcp add"))
        for x in c
    )
    assert rig.keychain() == {"agent-hub-launcher": LAUNCHER, "agent-hub-node": NODE}


def test_a_huge_marketplace_listing_does_not_make_it_re_add_the_marketplace(rig):
    """`claude plugin marketplace list | grep -q` under pipefail reported SIGPIPE as "not found" when grep quit early."""
    assert full_run(rig).returncode == 0  # the fake then lists 200 000 lines after agent-infra
    (rig.st / "claude.log").unlink()
    r = rig.run(tokens=[])
    assert r.returncode == 0 and "ok      marketplace agent-infra" in r.stdout
    assert not any(x.startswith("claude plugin marketplace add") for x in rig.lines("claude.log"))


def test_pressing_enter_skips_a_token_and_the_node_is_not_installed_without_its_token(rig):
    r = rig.run(tokens=[LAUNCHER, ""])
    assert r.returncode == 0, r.stdout + r.stderr
    assert set(rig.keychain()) == {"agent-hub-launcher"}
    assert "skipped agent-hub-node (rerun later)" in r.stdout
    assert "skipped: no Keychain item agent-hub-node yet" in r.stdout
    assert (
        not rig.plist.exists() and not rig.log.exists()
    )  # no node plist, launchd untouched: it would exit 2 and respawn forever
    # positive control: the same run WITH the node token installs it (test_first_run_...)
    r2 = rig.run(tokens=[NODE])
    assert r2.returncode == 0 and rig.plist.exists()


def test_skip_node_leaves_the_node_out_entirely(rig):
    r = rig.run("--skip-node", tokens=[LAUNCHER])
    assert r.returncode == 0, r.stdout + r.stderr
    assert (
        set(rig.keychain()) == {"agent-hub-launcher"}
        and not rig.plist.exists()
        and "skipped (--skip-node)" in r.stdout
    )


# ---------------------------------------------------------------- prerequisites: fail clearly, change nothing
def test_no_tailscale_is_a_clear_failure_before_anything_changes(rig):
    (rig.bin / "tailscale").unlink()
    r = rig.run(tokens=[], PATH=f"{rig.bin}:/usr/bin:/bin", HOME=str(rig.home))
    # the real macOS app path is checked too; on a machine without it this is the failure
    if not Path("/Applications/Tailscale.app/Contents/MacOS/Tailscale").exists():
        assert (
            r.returncode == 1
            and "FAIL: Tailscale not found. Install it and sign in, then rerun." in r.stderr
        )
        assert rig.keychain() == {} and not rig.zshenv.exists()


def test_tailscale_down_is_a_clear_failure(rig):
    (rig.st / "ts_down").write_text("")
    r = rig.run(tokens=[])
    assert (
        r.returncode == 1 and "Tailscale is not up (open the app, connect), then rerun" in r.stderr
    )
    assert rig.keychain() == {} and not rig.zshenv.exists()


@pytest.mark.parametrize("answer", ["503", "000", ""])
def test_an_unreachable_hub_is_a_clear_failure(rig, answer):
    (rig.st / "health").write_text(answer)
    r = rig.run(tokens=[])
    assert (
        r.returncode == 1
        and "/healthz answered" in r.stderr
        and "Is the Mini awake" not in r.stdout
    )  # message goes to stderr
    assert (
        "tailscale-expose.sh applied" in r.stderr
        and rig.keychain() == {}
        and not rig.zshenv.exists()
    )


def test_a_rejected_token_is_not_stored_and_says_what_to_do(rig):
    r = rig.run(tokens=[BAD])
    assert r.returncode == 1
    assert (
        "the hub REJECTED that token (HTTP 401): nothing stored" in r.stderr
        and "Create a new one and rerun" in r.stderr
    )
    assert rig.keychain() == {} and not rig.zshenv.exists()  # and nothing after step 2 ran
    assert BAD not in r.stdout + r.stderr + (rig.st / "curl.log").read_text()


def test_a_hub_that_cannot_check_the_token_stores_nothing(rig):
    (rig.st / "hub_down").write_text("")
    r = rig.run(tokens=[LAUNCHER])
    assert (
        r.returncode == 1
        and "could not check the token against" in r.stderr
        and rig.keychain() == {}
    )


def test_a_garbage_paste_is_refused(rig):
    r = rig.run(tokens=["not a token!"])
    assert (
        r.returncode == 1 and "does not look like a hub token" in r.stderr and rig.keychain() == {}
    )


def test_a_locked_keychain_is_reported_not_swallowed(rig):
    (rig.st / "keychain_locked").write_text("")
    r = rig.run(tokens=[LAUNCHER])
    assert r.returncode == 1 and rig.keychain() == {}
    assert "could not store the token in the Keychain" in r.stderr or "does not show" in r.stderr


def test_without_a_terminal_it_says_to_rerun_interactively(rig):
    r = rig.run()  # stdin is /dev/null and the Keychain is empty
    assert (
        r.returncode == 1
        and "no terminal to prompt on; rerun interactively" in r.stderr
        and rig.keychain() == {}
    )


def test_without_claude_the_plugin_step_fails_clearly(rig):
    (rig.bin / "claude").unlink()
    r = rig.run(tokens=[LAUNCHER, NODE])
    assert r.returncode == 1 and "claude CLI not found" in r.stderr
    assert not rig.plist.exists()  # never got as far as the node


# ---------------------------------------------------------------- arguments
def test_arguments_are_validated(rig):
    assert rig.run("--help").returncode == 0
    r = rig.run("--bogus")
    assert r.returncode == 2 and "unknown option" in r.stderr
    r = rig.run("--dry-run", HUB_MACHINE="Bad Name")
    assert r.returncode == 2 and "HUB_MACHINE" in r.stderr
    r = rig.run("--dry-run", MINI_HOST="evil.example/x y")
    assert r.returncode == 2 and "MINI_HOST" in r.stderr


def test_the_printed_mini_commands_are_the_real_ones(rig):
    r = rig.run("--dry-run")
    assert (
        "scripts/prod.sh hub agent create launcher-macbook --kind sdk_worker --machine macbook --scopes agents:spawn,hub:read,hub:send,hub:rooms,hub:tasks,brain:read,brain:read_content"
        in r.stdout
    )
    assert (
        "scripts/prod.sh hub agent create node-macbook --kind sdk_worker --machine macbook --scopes hub:read"
        in r.stdout
    )


# ---------------------------------------------------------------- teams on this Mac: what they leave behind
def test_teams_bring_a_clean_up_that_only_lists_until_somebody_says_otherwise(rig):
    rig.tool("tmux", "#!/bin/sh\nexit 0\n")
    agents = rig.home / "Library" / "LaunchAgents"
    sweep = agents / "com.agent-infra.disk-sweep-leaks.plist"
    assert "install-disk-sweep.sh --leaks --practice" in rig.run("--dry-run", "--teams").stdout
    assert not agents.exists()
    r = rig.run("--teams", tokens=[LAUNCHER, NODE, "goodteams0123456789abcdef"])
    assert r.returncode == 0, r.stdout + r.stderr
    text = sweep.read_text()
    assert "scripts/disk_sweep.py" in text and "--leaks" in text and "<string>--run</string>" not in text  # fmt: skip
    assert "practice: it lists and deletes nothing" in r.stdout
    # the daily one takes any old temp folder of the user's: not on a Mac somebody sits at
    assert not (agents / "com.agent-infra.disk-sweep.plist").exists()

    real = ROOT / "integrations" / "launchd" / "install-disk-sweep.sh"
    done = subprocess.run([str(real), "--leaks"], env=rig.env(UV=str(rig.bin / "uv")), capture_output=True, text=True)  # fmt: skip
    assert done.returncode == 0, done.stderr
    assert "<string>--run</string>" in sweep.read_text()
    assert not (agents / "com.agent-infra.disk-sweep.plist").exists()
    again = rig.run("--teams", tokens=[])
    assert again.returncode == 0 and "it cleans for real" in again.stdout
    assert "<string>--run</string>" in sweep.read_text(), "a second setup must not switch it back"


def test_without_teams_no_clean_up_is_set_up(rig):
    assert full_run(rig).returncode == 0
    assert not list((rig.home / "Library" / "LaunchAgents").glob("*disk-sweep*"))
