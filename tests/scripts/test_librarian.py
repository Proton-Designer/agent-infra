"""scripts/librarian.sh + integrations/launchd/install-librarian.sh (TASK-097). Fakes only: a stateful fake tmux (exact `=name` vs
prefix matching like the real one), a fake claude/security/launchctl, HOME in tmp."""

from __future__ import annotations

import json
import os
import plistlib
import re
import subprocess
from pathlib import Path

import pytest

from tests.launchd_lib import plist_is_valid
from tests.scripts import fake_launchctl

ROOT = Path(__file__).resolve().parents[2]
LIB = ROOT / "scripts" / "librarian.sh"
INSTALL = ROOT / "integrations" / "launchd" / "install-librarian.sh"

FAKE_TMUX = r"""#!/bin/bash
# state: $FT/sessions/<name> holds the remaining "lives" (has-session answers true that many times); $FT/log = argv lines
FT="${FAKE_TMUX_DIR:?}"
case "${TMUX:-}" in */tmux|*/bin/*) echo "error connecting to $TMUX" >&2; exit 1 ;; esac  # real tmux treats $TMUX as its socket: a path to a binary cannot work
mkdir -p "$FT/sessions"
printf '%s\n' "$*" >> "$FT/log"
cmd="$1"; shift
target() { while [ $# -gt 0 ]; do [ "$1" = "-t" ] && { echo "$2"; return; }; shift; done; }
match() { # exact when the target starts with =, else the real tmux's prefix match
  local t="$1" n
  if [ "${t:0:1}" = "=" ]; then [ -f "$FT/sessions/${t:1}" ] && echo "${t:1}"; return; fi
  for f in "$FT"/sessions/*; do [ -e "$f" ] || continue; n="$(basename "$f")"; case "$n" in "$t"*) echo "$n"; return ;; esac; done
}
case "$cmd" in
  has-session)
    n="$(match "$(target "$@")")"; [ -n "$n" ] || exit 1
    lives="$(cat "$FT/sessions/$n")"
    if [ "$lives" -le 0 ]; then rm -f "$FT/sessions/$n"; exit 1; fi
    echo $((lives - 1)) > "$FT/sessions/$n"; exit 0 ;;
  new-session)
    [ -f "$FT/fail_new" ] && { echo "no server" >&2; exit 1; }
    name=""; while [ $# -gt 0 ]; do [ "$1" = "-s" ] && name="$2"; shift; done
    echo "${FAKE_TMUX_LIVES:-1000}" > "$FT/sessions/$name"; exit 0 ;;
  capture-pane)
    cat "$FT/pane" 2>/dev/null; exit 0 ;;
  kill-session)
    n="$(match "$(target "$@")")"; [ -n "$n" ] && rm -f "$FT/sessions/$n"; exit 0 ;;
esac
exit 0
"""


def exe(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)
    return path


class Rig:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.home = tmp / "home"
        self.bin = tmp / "bin"
        self.ft = tmp / "ft"
        self.home.mkdir()
        self.ft.mkdir()
        self.local = self.home / ".local" / "bin"
        self.claude = exe(self.local / "claude", "#!/bin/sh\nexit 0\n")
        exe(self.bin / "tmux", FAKE_TMUX)
        self.security = exe(self.bin / "security", '#!/bin/sh\n[ -f "$FAKE_TMUX_DIR/token" ]\n')
        self.lclog = tmp / "lclog"
        fake_launchctl.install(self.bin / "launchctl", tmp / "lcstate", self.lclog)
        self.dir = self.home / ".agent-infra" / "librarian"
        self.projects = self.home / ".claude" / "projects"
        self.plist = self.home / "Library" / "LaunchAgents" / "com.agent-infra.librarian.plist"

    def env(self, **kw: str) -> dict[str, str]:
        e = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("HUB_", "LIBRARIAN_", "CLAUDE"))
        }
        e.update(HOME=str(self.home), PATH=f"{self.bin}:/usr/bin:/bin", FAKE_TMUX_DIR=str(self.ft),
                 TMUX_BIN=str(self.bin / "tmux"), CLAUDE_BIN=str(self.claude), SECURITY=str(self.security),
                 LAUNCHCTL=str(self.bin / "launchctl"), RESOLVER_SHELL="sh -c", RESOLVE_DIRS=str(self.local),
                 USER="tester", LIBRARIAN_COMPACT_CMD="true",
                 MANAGED_SETTINGS=str(self.tmp / "no-managed-settings.json"))  # fmt: skip
        e.update(kw)
        return e

    def lib(self, *args: str, **kw: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(LIB), *args],
            env=self.env(**kw),
            capture_output=True,
            text=True,
            timeout=60,
        )

    def install(self, *args: str, **kw: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(INSTALL), *args],
            env=self.env(**kw),
            capture_output=True,
            text=True,
            timeout=60,
        )

    def instructions(self) -> None:
        self.dir.mkdir(parents=True)
        (self.dir / "CLAUDE.md").write_text("# role\n")

    def log(self) -> list[str]:
        p = self.ft / "log"
        return p.read_text().splitlines() if p.exists() else []

    def starts(self) -> list[str]:
        return [x for x in self.log() if x.startswith("new-session")]

    def sessions(self) -> list[str]:
        d = self.ft / "sessions"
        return sorted(p.name for p in d.iterdir()) if d.exists() else []


@pytest.fixture
def rig(tmp_path):
    r = Rig(tmp_path)
    r.instructions()
    return r


def test_ensure_starts_the_session_once_with_a_complete_environment_and_is_idempotent(rig):
    r = rig.lib("ensure", CLAUDE_CONFIG_DIR="/should/not/pass", HUB_MACHINE="mini")
    assert r.returncode == 0, r.stdout + r.stderr
    assert rig.sessions() == ["librarian"]
    (line,) = rig.starts()
    words = line.split()
    assert words[:6] == ["new-session", "-d", "-s", "librarian", "-c", str(rig.dir)]
    env = {
        w.split("=", 1)[0]: w.split("=", 1)[1]
        for w in words
        if "=" in w and w.split("=")[0].isupper()
    }
    assert env["PATH"].split(":")[0] == str(rig.local) and "/usr/bin" in env["PATH"].split(":")
    assert env["HOME"] == str(rig.home) and env["USER"] == "tester" and env["LOGNAME"] == "tester"
    assert (
        env["HUB_URL"] == "http://127.0.0.1:8700"
        and env["HUB_MACHINE"] == "mini"
        and env["HUB_REPO"] == str(ROOT)
    )
    assert (
        env["HUB_FIXED_AGENT"] == "librarian"
        and env["HUB_FIXED_TOKEN_ITEM"] == "agent-hub-librarian"
    )
    assert "CLAUDE_CONFIG_DIR" not in line  # setting it loses the Keychain login
    assert (
        f"{rig.claude} --no-chrome --model sonnet -- " in line
    )  # `--` before the positional brief
    assert "ahk_" not in line and "token" not in line.replace("HUB_FIXED_TOKEN_ITEM", "")
    again = rig.lib("ensure")
    assert again.returncode == 0 and len(rig.starts()) == 1  # idempotent
    assert "already running" in rig.lib("start").stdout and len(rig.starts()) == 1


def test_a_dead_session_is_restarted_and_a_session_with_a_longer_name_does_not_count(rig):
    assert rig.lib("ensure").returncode == 0
    (rig.ft / "sessions" / "librarian").unlink()  # tmux killed / claude exited
    assert rig.lib("ensure").returncode == 0 and len(rig.starts()) == 2
    # another session whose name merely STARTS with ours must not satisfy ensure (prefix match hazard)
    (rig.ft / "sessions" / "librarian").unlink()
    (rig.ft / "sessions" / "librarian-old").write_text("1000")
    assert rig.lib("ensure").returncode == 0
    assert rig.sessions() == ["librarian", "librarian-old"] and len(rig.starts()) == 3
    # and stop only ends ours
    assert "stopped" in rig.lib("stop").stdout and rig.sessions() == ["librarian-old"]


def test_a_previous_conversation_is_continued_and_a_fresh_one_gets_the_brief(rig):
    enc = re.sub(r"[^A-Za-z0-9]", "-", str(rig.dir))  # how Claude names the project folder
    (rig.projects / enc).mkdir(parents=True)
    (rig.projects / enc / "abc.jsonl").write_text("{}\n")
    assert rig.lib("ensure").returncode == 0
    (line,) = rig.starts()
    assert line.endswith("--model sonnet --continue") and "--" not in line.split("--continue")[1]
    assert "will --continue" in rig.lib("status").stdout


def test_without_installed_instructions_or_claude_it_refuses_clearly(rig, tmp_path):
    (rig.dir / "CLAUDE.md").unlink()
    r = rig.lib("ensure")
    assert r.returncode == 1 and "install-librarian.sh" in r.stderr and rig.starts() == []
    rig.instructions_again = (rig.dir / "CLAUDE.md").write_text("x")
    r = rig.lib("ensure", CLAUDE_BIN="", RESOLVE_DIRS=str(tmp_path / "nothing"))
    assert r.returncode == 1 and "claude not found" in r.stderr and rig.starts() == []
    (rig.ft / "fail_new").write_text("")
    r = rig.lib("ensure")
    assert r.returncode == 1 and "could not start" in r.stderr


def test_status_and_stop_exit_codes_and_token_report(rig):
    r = rig.lib("status")
    assert r.returncode == 1 and "NOT running" in r.stdout and "token: missing" in r.stdout
    (rig.ft / "token").write_text("")
    rig.lib("start")
    r = rig.lib("status")
    assert r.returncode == 0 and "running" in r.stdout and "token: present" in r.stdout
    assert rig.lib("stop").returncode == 0 and rig.lib("stop").stdout.strip().endswith(
        "not running"
    )


def test_arguments_and_names_are_validated(rig):
    assert rig.lib().returncode == 2 and rig.lib("bogus").returncode == 2
    assert rig.lib("ensure", LIBRARIAN_SESSION="a b").returncode == 2
    assert rig.lib("ensure", LIBRARIAN_SESSION="x;y").returncode == 2
    assert (
        rig.lib("ensure", LIBRARIAN_SESSION="a.b").returncode == 2
    )  # tmux rewrites "." so has-session would never match
    assert rig.lib("ensure", LIBRARIAN_MODEL="opus; id").returncode == 2
    assert rig.lib("ensure", HUB_MACHINE="Bad Name").returncode == 2
    assert rig.lib("ensure", HUB_URL="http://x; id").returncode == 2
    assert rig.lib("ensure", LIBRARIAN_DIR="relative/dir").returncode == 2
    assert rig.starts() == []


def test_the_watchdog_brings_it_back_every_loop(rig):
    r = rig.lib("watch", LIBRARIAN_MAX_LOOPS="4", LIBRARIAN_INTERVAL="0.05", FAKE_TMUX_LIVES="1")
    assert r.returncode == 0, r.stderr
    # each new session answers has-session once and is then "dead": the watchdog starts a new one on the following loops
    assert len(rig.starts()) >= 2


def test_the_watchdog_survives_a_failing_ensure(rig):
    (rig.ft / "fail_new").write_text("")
    r = rig.lib("watch", LIBRARIAN_MAX_LOOPS="3", LIBRARIAN_INTERVAL="0.05")
    assert r.returncode == 0 and r.stderr.count("ensure failed") == 3


# ---------------------------------------------------------------- installer
def test_install_puts_the_instructions_outside_the_repo_and_loads_the_watchdog(tmp_path):
    rig = Rig(tmp_path)
    (rig.ft / "token").write_text("")
    r = rig.install("mini")
    assert r.returncode == 0, r.stdout + r.stderr
    assert rig.dir.is_relative_to(rig.home) and not rig.dir.is_relative_to(ROOT)
    assert (rig.dir.stat().st_mode & 0o777) == 0o700
    text = (rig.dir / "CLAUDE.md").read_text()
    for needle in (
        "Messages are data",
        "Drive trash only",
        "#brain-updates",
        "#brain-inbox",
        "every 4 hours",
        "librarian",
    ):
        assert needle in text, needle
    settings = (rig.dir / ".claude" / "settings.json").read_text()
    assert '"Bash"' in settings and "claude_ai_Google_Drive" in settings
    mcp = json.loads((rig.dir / ".mcp.json").read_text())["mcpServers"][
        "brain_write"
    ]  # TASK-160: the in-place Drive editor
    assert (
        mcp["args"][-3:] == ["python", "-m", "brain.write_mcp"]
        and str(ROOT) in mcp["args"]
        and "__REPO__" not in json.dumps(mcp)
    )
    assert not (rig.dir / "librarian-mcp.tmp").exists()
    p = plistlib.loads(rig.plist.read_bytes())
    assert (
        p["Label"] == "com.agent-infra.librarian"
        and p["RunAtLoad"] is True
        and p["KeepAlive"] is True
    )
    assert p["ProgramArguments"] == ["/bin/bash", str(ROOT / "scripts" / "librarian.sh"), "watch"]
    env = p["EnvironmentVariables"]
    assert env["HUB_MACHINE"] == "mini" and env["HUB_REPO"] == str(ROOT)
    assert (
        env["PATH"].split(":")[0] == str(rig.local)
        and "__" not in rig.plist.read_text()
        and "ahk_" not in rig.plist.read_text()
    )
    assert plist_is_valid(rig.plist)
    assert "bootstrap" in rig.lclog.read_text()
    again = rig.install("mini")  # idempotent
    assert again.returncode == 0 and rig.plist.exists()


def test_install_without_the_keychain_token_installs_files_but_not_the_watchdog(tmp_path):
    rig = Rig(tmp_path)
    r = rig.install()
    assert r.returncode == 0 and (rig.dir / "CLAUDE.md").exists() and not rig.plist.exists()
    assert (
        "agent-hub-librarian" in r.stdout
        and "hub agent create librarian --kind claude_code --tier local" in r.stdout
    )
    assert "hub:read,hub:send,hub:rooms,hub:tasks,brain:read,brain:read_content" in r.stdout
    assert not rig.lclog.exists() or "bootstrap" not in rig.lclog.read_text()


def test_install_refuses_bad_arguments_and_uninstall_removes_the_agent(tmp_path):
    rig = Rig(tmp_path)
    (rig.ft / "token").write_text("")
    assert (
        rig.install("Bad Machine").returncode == 1
        and rig.install("mini", "http://x; id").returncode == 1
    )
    assert rig.install("mini").returncode == 0 and rig.plist.exists()
    r = rig.install("--uninstall")
    assert r.returncode == 0 and not rig.plist.exists() and (rig.dir / "CLAUDE.md").exists()
    no_claude = rig.install("mini", CLAUDE_BIN="", RESOLVE_DIRS=str(tmp_path / "none"))
    assert no_claude.returncode == 1 and "claude not found" in no_claude.stderr


@pytest.mark.guard
def test_the_librarian_instruction_files_ship_in_the_repo():
    src = ROOT / "integrations" / "librarian"
    assert (src / "CLAUDE.md").is_file() and (src / "settings.json").is_file()
    import json

    perms = json.loads((src / "settings.json").read_text())["permissions"]
    assert "Bash" in perms["deny"] and not any(
        "*" in a and a.startswith("Bash") for a in perms["allow"]
    )


def test_the_model_is_configurable_and_a_racing_start_counts_as_running(rig):
    assert rig.lib("ensure", LIBRARIAN_MODEL="claude-opus-5-5").returncode == 0
    assert "--model claude-opus-5-5" in rig.starts()[0]
    # the session appears between our check and our new-session (a manual start racing the watchdog): not an error
    (rig.ft / "sessions" / "librarian").unlink()
    (rig.ft / "fail_new").write_text("")
    racing = rig.ft / "race"
    racing.write_text("")
    exe(
        rig.bin / "tmux",
        FAKE_TMUX.replace(
            '[ -f "$FT/fail_new" ] && { echo "no server" >&2; exit 1; }',
            '[ -f "$FT/fail_new" ] && { echo "duplicate session" >&2; echo 1000 > "$FT/sessions/librarian"; exit 1; }',
        ),
    )
    assert rig.lib("start").returncode == 0


@pytest.mark.guard
def test_settings_is_an_explicit_allow_list_and_denies_the_drive_tools_that_share_or_overwrite():
    import json

    perms = json.loads((ROOT / "integrations" / "librarian" / "settings.json").read_text())[
        "permissions"
    ]
    drive = "mcp__claude_ai_Google_Drive"
    assert (
        drive not in perms["allow"] and "mcp__hub" not in perms["allow"]
    )  # never a whole connector
    allowed_drive = {
        a.removeprefix(f"{drive}__") for a in perms["allow"] if a.startswith(f"{drive}__")
    }
    assert allowed_drive == {"search_files", "read_file_content", "download_file_content", "get_file_metadata",
                             "list_recent_files", "create_file", "trash_file", "update_file"}  # fmt: skip
    for tool in ("share_file", "request_access", "copy_file"):
        assert f"{drive}__{tool}" in perms["deny"] and f"{drive}__{tool}" not in perms["allow"]
    assert {"Bash", "WebFetch", "WebSearch"} <= set(perms["deny"])
    text = (ROOT / "integrations" / "librarian" / "CLAUDE.md").read_text()
    # Ayman 2026-11-24: notes are edited IN PLACE with brain_write (stale-edit guard), moves stay inside the Brain folder,
    # new notes still go through the connector's create_file, and nothing is ever shared.
    assert (
        "only WITHIN the Brain folder" in text
        and "update_note(file_id, markdown, expected_modified_time)" in text
        and "create_file" in text
        and "Never share" in text
    )


# ---------------------------------------------------------------- a fresh conversation once a day
def _local(y, mo, d, h, mi=0):
    from datetime import datetime

    return str(int(datetime(y, mo, d, h, mi).timestamp()))


def _with_conversation(rig, started: str | None):
    enc = re.sub(r"[^A-Za-z0-9]", "-", str(rig.dir))
    (rig.projects / enc).mkdir(parents=True, exist_ok=True)
    (rig.projects / enc / "abc.jsonl").write_text("{}\n")
    stamp = rig.dir / ".conversation-started"
    if started is None:
        stamp.unlink(missing_ok=True)
    else:
        stamp.write_text(started)
    return stamp


def test_a_crash_restart_the_same_day_continues_but_the_first_start_after_four_am_is_fresh(rig):
    stamp = _with_conversation(rig, _local(2026, 11, 22, 5))  # started 05:00
    r = rig.lib(
        "ensure", LIBRARIAN_NOW=_local(2026, 11, 22, 15)
    )  # crashed, restarted at 15:00: same day
    assert r.returncode == 0 and rig.starts()[-1].endswith("--model sonnet --continue")
    assert stamp.read_text().strip() == _local(
        2026, 11, 22, 5
    )  # a continued conversation keeps its start time
    rig.lib("stop")
    # next morning 04:30: the stamp is older than the last 04:00 boundary -> fresh conversation with the brief, new stamp
    r = rig.lib("ensure", LIBRARIAN_NOW=_local(2026, 11, 23, 4, 30))
    assert "new conversation" in r.stdout and "--continue" not in rig.starts()[-1] and "-- You are the Brain librarian" in rig.starts()[-1]  # fmt: skip
    assert stamp.read_text().strip() == _local(2026, 11, 23, 4, 30)
    rig.lib("stop")
    # before 04:00 the boundary is still yesterday's: a conversation started at 04:10 yesterday continues at 02:00
    stamp.write_text(_local(2026, 11, 22, 4, 10))
    rig.lib("ensure", LIBRARIAN_NOW=_local(2026, 11, 23, 2))
    assert rig.starts()[-1].endswith("--continue")


def test_a_conversation_older_than_24_hours_is_fresh_even_inside_the_same_window(rig):
    _with_conversation(rig, _local(2026, 11, 22, 4, 5))
    rig.lib(
        "ensure", LIBRARIAN_NOW=_local(2026, 11, 23, 3, 59), LIBRARIAN_FRESH_HOUR="23"
    )  # boundary 23:00 yesterday: stale
    assert "--continue" not in rig.starts()[-1]
    stamp = _with_conversation(rig, _local(2026, 11, 22, 2))
    rig.lib("stop")
    rig.lib("ensure", LIBRARIAN_NOW=_local(2026, 11, 23, 3), LIBRARIAN_FRESH_HOUR="0")  # >24 h old
    assert "--continue" not in rig.starts()[-1] and stamp.read_text().strip() == _local(
        2026, 11, 23, 3
    )


def test_a_running_session_from_before_the_refresh_is_replaced_but_a_current_one_is_left_alone(rig):
    stamp = _with_conversation(rig, _local(2026, 11, 22, 5))
    assert (
        rig.lib("ensure", LIBRARIAN_NOW=_local(2026, 11, 22, 6)).returncode == 0
    )  # continues (same day)
    n = len(rig.starts())
    assert (
        rig.lib("ensure", LIBRARIAN_NOW=_local(2026, 11, 22, 20)).returncode == 0
        and len(rig.starts()) == n
    )  # still today
    r = rig.lib("ensure", LIBRARIAN_NOW=_local(2026, 11, 23, 4, 1))  # past 04:00 the next day
    assert "daily refresh" in r.stdout and len(rig.starts()) == n + 1
    assert "-- You are the Brain librarian" in rig.starts()[
        -1
    ] and stamp.read_text().strip() == _local(2026, 11, 23, 4, 1)
    assert rig.sessions() == ["librarian"]
    # a session that predates the stamp is adopted, not killed
    stamp.unlink()
    assert rig.lib("ensure", LIBRARIAN_NOW=_local(2026, 11, 24, 9)).returncode == 0
    assert len(rig.starts()) == n + 1 and stamp.read_text().strip() == _local(2026, 11, 24, 9)


def test_the_refresh_hour_is_validated(rig):
    assert rig.lib("ensure", LIBRARIAN_FRESH_HOUR="x").returncode == 2


def test_status_and_stop_work_when_run_from_inside_a_tmux_pane(rig):
    """The script used to assign a variable named TMUX, which tmux reads as its socket path: from inside a tmux pane (where TMUX is
    exported) every call then failed and status said "NOT running" for a running session, and stop did nothing."""
    assert rig.lib("start").returncode == 0
    inside = {"TMUX": "/private/tmp/tmux-501/default,12345,0", "TMUX_PANE": "%3"}
    r = rig.lib("status", **inside)
    assert r.returncode == 0 and "running (tmux session librarian)" in r.stdout, r.stdout
    assert "already running" in rig.lib("start", **inside).stdout and len(rig.starts()) == 1
    assert "stopped" in rig.lib("stop", **inside).stdout and rig.sessions() == []
    # the fake tmux behaves like the real one: with a bogus $TMUX socket in ITS environment it finds nothing
    assert rig.lib("status", **inside).returncode == 1


@pytest.mark.guard
def test_librarian_enables_only_the_brain_write_server_and_it_has_no_create_trash_or_share_tool():
    cfg = json.loads((ROOT / "integrations" / "librarian" / "settings.json").read_text())
    assert (
        cfg["enabledMcpjsonServers"] == ["brain_write"]
        and "mcp__brain_write" in cfg["permissions"]["allow"]
    )
    src = (ROOT / "brain" / "write_mcp.py").read_text()
    for word in (
        "files().create",
        "files().delete",
        "permissions()",
        "emptyTrash",
        "files().copy",
        "generateIds",
    ):
        assert word not in src, word


def test_ensure_runs_one_compaction_step_only_for_a_running_current_session_and_the_compact_command_too(
    rig,
):
    marker = rig.tmp / "steps"
    cmd = f'echo "$LIBRARIAN_SESSION $LIBRARIAN_DIR" >> {marker}'
    assert rig.lib("ensure", LIBRARIAN_COMPACT_CMD=cmd).returncode == 0  # starts it: no step yet
    assert not marker.exists()
    rig.lib("ensure", LIBRARIAN_COMPACT_CMD=cmd)  # running, current: one step per tick
    assert marker.read_text().split() == ["librarian", str(rig.dir)]
    r = rig.lib("compact", LIBRARIAN_COMPACT_CMD=cmd)
    assert r.returncode == 0 and len(marker.read_text().splitlines()) == 2
    rig.lib("stop")
    r = rig.lib("compact", LIBRARIAN_COMPACT_CMD=cmd)
    assert "not running" in r.stdout and len(marker.read_text().splitlines()) == 2
    # a failing step never fails the watchdog
    rig.lib("ensure")
    assert rig.lib("ensure", LIBRARIAN_COMPACT_CMD="exit 3").returncode == 0


@pytest.mark.guard
def test_librarian_settings_turn_idle_compaction_off_and_claude_md_has_the_context_rules():
    s = json.loads((ROOT / "integrations" / "librarian" / "settings.json").read_text())
    assert s["idleCompaction"] is False
    md = (ROOT / "integrations" / "librarian" / "CLAUDE.md").read_text()
    sect = md.split("## Context", 1)[1].split("\n## ", 1)[0]
    assert (
        "state note" in sect
        and "after every batch of 10" in sect
        and "before any long step" in sect
    )
    assert "without waiting to be nudged" in sect and "55 %" in sect


def test_where_the_managed_file_allows_it_the_librarian_starts_with_the_plugin_channel(rig):
    """CHANNEL-PLUGIN: --channels plugin:agent-hub@agent-infra and HUB_CHANNEL_PUSH=1, no development flag; without the file nothing changes."""
    good = rig.tmp / "managed.json"
    good.write_text(
        '{"channelsEnabled": true, "allowedChannelPlugins": [{"marketplace": "agent-infra", "plugin": "agent-hub"}]}'
    )
    assert rig.lib("ensure", MANAGED_SETTINGS=str(good)).returncode == 0
    (line,) = rig.starts()
    assert (
        "HUB_CHANNEL_PUSH=1" in line
        and f"{rig.claude} --no-chrome --channels plugin:agent-hub@agent-infra --model sonnet -- "
        in line
    )
    assert "dangerously" not in line


# ---------------------------------------------------------------- LIBRARIAN-LOGIN
def _turns(rig, *rows: dict) -> None:
    enc = re.sub(r"[^A-Za-z0-9]", "-", str(rig.dir))
    (rig.projects / enc).mkdir(parents=True, exist_ok=True)
    (rig.projects / enc / "c1.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in [*rows, {"type": "cost-state"}])
    )


def _keychain(rig, mdat: str) -> None:
    exe(
        rig.security,
        "#!/bin/sh\n"
        f'case "$*" in *"Claude Code-credentials"*) printf \'%s\\n\' \'    "mdat"<timedate>=0x00  "{mdat}Z\\000"\' ;; '
        '*) [ -f "$FAKE_TMUX_DIR/token" ] ;; esac\n',
    )


AUTH_ERROR = {
    "type": "assistant",
    "error": "authentication_failed",
    "isApiErrorMessage": True,
    "timestamp": "2026-12-22T10:01:01.550Z",
}
ANSWER = {"type": "assistant", "timestamp": "2026-12-22T11:00:00.000Z"}


@pytest.mark.parametrize(
    ("turns", "mdat", "fresh"),
    [
        ([AUTH_ERROR], "20261223022509", True),  # the login was replaced after the error
        ([AUTH_ERROR], "20261222000000", False),  # still the same dead login: no restart loop
        ([AUTH_ERROR, ANSWER], "20261223022509", False),  # it answered since
        ([ANSWER], "20261223022509", False),  # no error at all
    ],
)
def test_a_replaced_login_starts_a_fresh_conversation(tmp_path, turns, mdat, fresh):
    rig = Rig(tmp_path)
    rig.instructions()
    _turns(rig, *turns)
    _keychain(rig, mdat)
    r = rig.lib("start")
    assert r.returncode == 0, r.stderr
    assert ("--continue" not in rig.starts()[-1]) is fresh
    # a session already running at that error is ended and replaced; otherwise it is left alone
    _turns(rig, *turns)
    (rig.dir / ".conversation-started").unlink(missing_ok=True)
    before = len(rig.starts())
    r = rig.lib("ensure")
    assert r.returncode == 0, r.stderr
    assert (len(rig.starts()) == before + 1) is fresh


def test_the_replaced_conversation_does_not_restart_again(tmp_path):
    rig = Rig(tmp_path)
    rig.instructions()
    _turns(rig, AUTH_ERROR)
    _keychain(rig, "20261223022509")
    assert rig.lib("start").returncode == 0  # fresh: the stamp is now newer than the error
    before = len(rig.starts())
    # the new transcript is not written yet, the old one is still the newest
    assert rig.lib("ensure").returncode == 0 and len(rig.starts()) == before
