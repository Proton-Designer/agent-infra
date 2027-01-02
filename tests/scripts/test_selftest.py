"""scripts/selftest.sh + selftest_post.py + install-selftest.sh (TASK-064) with fakes only: fake tool scripts, a fake
poster, a fake security/launchctl. Nothing posts anywhere, nothing touches a real LaunchAgents dir."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import plistlib
import stat
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tests.scripts import fake_launchctl

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "selftest_post", ROOT / "scripts" / "selftest_post.py"
)
assert SPEC is not None and SPEC.loader is not None
sp = importlib.util.module_from_spec(SPEC)
sys.modules["selftest_post"] = sp
SPEC.loader.exec_module(sp)

TOKEN = "ahk_TESTTOKEN_do_not_leak_123"
LEAK = "xoxb-1234567890-LEAKYLEAKYLEAK"  # what a failing tool might print: must never reach the summary


class Rig:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.bin = tmp / "bin"
        self.bin.mkdir()
        self.log = tmp / "log"
        self.posted = tmp / "posted.txt"
        for name in ("redteam_due", "dod", "drill_backup", "tsx", "fallback", "demo", "stale"):
            self.tool(name)
        (self.bin / "post").write_text(
            f'#!/bin/sh\necho "post token=${{HUB_TOKEN_SELFTEST:+set}}" >> "{self.log}"\ncp "$1" "{self.posted}"\n[ -f "{tmp}/post_fails" ] && exit 1\nexit 0\n'
        )
        (self.bin / "security").write_text(
            f'#!/bin/sh\n[ -f "{tmp}/no_keychain" ] && exit 44\necho "{TOKEN}"\n'
        )
        for f in self.bin.iterdir():
            f.chmod(0o755)

    def tool(self, name: str) -> None:
        p = self.bin / name
        p.write_text(
            f'#!/bin/sh\necho "{name} $* admin=${{HUB_TOKEN_ADMIN:+set}}" >> "{self.log}"\n'
            f'echo "detail {LEAK}"; echo "detail {LEAK}" >&2\n[ -f "{self.tmp}/fail_{name}" ] && exit 1\nexit 0\n'
        )

    def fail(self, name: str) -> None:
        (self.tmp / f"fail_{name}").write_text("")

    def run(
        self, **env: str
    ) -> subprocess.CompletedProcess[str]:  # runs under a lax umask: 0600 must come from the script
        e = {
            **os.environ, "DOD": str(self.bin / "dod"), "DRILL_BACKUP": str(self.bin / "drill_backup"),
            "STALE": str(self.bin / "stale"), "TSX": str(self.bin / "tsx"), "FALLBACK": str(self.bin / "fallback"), "TASKCHECK": str(self.bin / "demo"), "POST": str(self.bin / "post"),
            "REDTEAM_DUE": str(self.bin / "redteam_due"),
            "SECURITY": str(self.bin / "security"), "CAFFEINATE": "", "COST": "", "VERSIONS": "", **env,
        }  # fmt: skip
        e.setdefault("AGENT_INFRA_DATA", str(self.tmp / "data"))  # never the real data dir
        e.pop("HUB_TOKEN_SELFTEST", None)
        e.update({k: v for k, v in env.items()})
        return subprocess.run(
            ["bash", str(ROOT / "scripts" / "selftest.sh")],
            env=e,
            capture_output=True,
            text=True,
            timeout=60,
            preexec_fn=lambda: os.umask(0o022),
        )

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


def test_all_pass_runs_the_four_cheap_items_posts_once_and_exits_0(rig):
    r = rig.run()
    assert r.returncode == 0, r.stdout + r.stderr
    assert rig.posted.read_text().split("\n")[:-1] == [
        "redteam-due PASS", "dod-check PASS", "backup-drill PASS", "funnel-exposure PASS", "fallback-access PASS", "stale-code PASS", "task-roundtrip PASS",
    ]  # fmt: skip
    calls = rig.calls()
    assert [c.split()[0] for c in calls] == [
        "redteam_due",
        "dod",
        "drill_backup",
        "tsx",
        "fallback",
        "stale",
        "demo",
        "post",
    ]  # exactly one post
    assert "dod --json" in calls[1] and "tsx check" in calls[3]


def test_the_dod_json_is_saved_0600_for_the_console_and_garbage_is_not(rig):
    good = rig.bin / "dod"
    good.write_text(
        f'#!/bin/sh\necho "dod $*" >> "{rig.log}"\necho \'{{"checks": [{{"section": "ram"}}], "exit": 0}}\'\n'
    )
    r = rig.run()
    assert r.returncode == 0, r.stdout + r.stderr
    f = rig.tmp / "data" / "selftest" / "last-dod.json"
    assert (
        json.loads(f.read_text())["checks"][0]["section"] == "ram"
        and stat.S_IMODE(f.stat().st_mode) == 0o600
    )
    assert not list(f.parent.glob("*.tmp.*"))
    # a RED dod-check (exit 1) still saves its JSON: the console shows the RAM number either way; the item FAILs
    good.write_text('#!/bin/sh\necho \'{"checks": [], "exit": 1}\'\nexit 1\n')
    r = rig.run()
    assert (
        r.returncode == 1
        and "dod-check FAIL" in rig.posted.read_text()
        and json.loads(f.read_text())["exit"] == 1
    )
    assert (
        stat.S_IMODE(f.parent.stat().st_mode) == 0o700
    )  # the directory is private too (the rig runs under a lax umask)
    # a truncated object that still ends in a brace, and a JSON array, never replace the snapshot
    for junk in ('{"checks": [1, 2,\n}', '[{"exit": 7}]'):
        good.write_text(f"#!/bin/sh\ncat <<'EOF'\n{junk}\nEOF\nexit 1\n")
        rig.run()
        assert json.loads(f.read_text())["exit"] == 1
    # output that is not a JSON object (a crash trace) never replaces the snapshot
    good.write_text('#!/bin/sh\necho "Traceback: boom xoxb-LEAK"\nexit 1\n')
    rig.run()
    assert json.loads(f.read_text())["exit"] == 1


def test_the_default_rig_run_leaves_no_snapshot_from_non_json_output(rig):
    rig.run()  # the fake dod prints 'detail xoxb-...' (not JSON)
    assert not (rig.tmp / "data" / "selftest" / "last-dod.json").exists()


def test_a_failing_item_is_reported_but_the_rest_still_run_and_the_exit_is_1(rig):
    rig.fail("tsx")
    r = rig.run()
    assert r.returncode == 1
    assert (
        "funnel-exposure FAIL" in rig.posted.read_text()
        and rig.posted.read_text().count("FAIL") == 1
    )
    assert [c.split()[0] for c in rig.calls()] == [
        "redteam_due",
        "dod",
        "drill_backup",
        "tsx",
        "fallback",
        "stale",
        "demo",
        "post",
    ]  # no short-circuit
    for n in ("dod", "drill_backup", "demo"):
        rig.fail(n)
    assert rig.run().returncode == 1 and rig.posted.read_text().count("FAIL") == 4


def test_a_failed_post_is_exit_1_even_when_every_item_passed(rig):
    (rig.tmp / "post_fails").write_text("")
    r = rig.run()
    assert r.returncode == 1 and "could not post" in r.stderr


def test_no_token_means_exit_2_and_nothing_runs(rig):
    (rig.tmp / "no_keychain").write_text("")
    r = rig.run()
    assert r.returncode == 2 and "install-selftest.sh" in r.stderr and rig.calls() == []


def test_the_token_comes_from_the_environment_or_the_keychain_and_only_reaches_the_demo_and_the_poster_by_env(
    rig,
):
    for env in ({}, {"HUB_TOKEN_SELFTEST": TOKEN}):
        rig.log.unlink(missing_ok=True)
        r = rig.run(**env)
        assert r.returncode == 0
        calls = rig.calls()
        assert any(
            c.startswith("demo") and c.endswith("admin=set") for c in calls
        )  # the demo gets it as HUB_TOKEN_ADMIN
        assert next(c for c in calls if c.startswith("dod")).endswith("admin=")  # nobody else does
        assert "post token=set" in calls
        assert TOKEN not in r.stdout + r.stderr + "".join(calls)  # never printed, never in argv


def test_tool_output_never_reaches_the_summary_or_the_console(rig):
    rig.fail("dod")
    r = rig.run()
    assert LEAK not in r.stdout + r.stderr + rig.posted.read_text()
    assert (
        r.stdout.strip()
        == "selftest: redteam-due PASS dod-check FAIL backup-drill PASS funnel-exposure PASS fallback-access PASS stale-code PASS task-roundtrip PASS"
    )


@pytest.mark.guard
def test_it_never_calls_a_destructive_drill():
    text = (ROOT / "scripts" / "selftest.sh").read_text()
    code = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    for bad in ("drill-neo4j", "drill-restart", "brain wipe", "bootout", "kickstart", "kill"):
        assert bad not in code, bad


# ------------------------------------------------------------------ the poster
ITEMS = [("dod-check", True), ("backup-drill", False)]


def test_compose_is_names_and_verdicts_only_and_rejects_anything_else():
    text = sp.compose(ITEMS, datetime(2026, 11, 23, 4, 30, tzinfo=UTC))
    assert text == "selftest 2026-11-23 04:30 UTC: FAIL (1/2) dod-check PASS · backup-drill FAIL"
    assert sp.compose([("a", True)], datetime(2026, 11, 23, tzinfo=UTC)).startswith(
        "selftest 2026-11-23 00:00 UTC: PASS (1/1)"
    )
    for bad in (
        "dod-check PASS extra",
        f"dod-check {LEAK}",
        "Bad_Name PASS",
        "x" * 40 + " PASS",
        "dod-check MAYBE",
        "",
    ):
        with pytest.raises(ValueError):
            sp.parse_results(bad)
    with pytest.raises(ValueError):
        sp.parse_results("\n".join(f"i{n} PASS" for n in range(20)))


def test_post_requires_the_selftest_agent_at_local_tier_and_sends_to_ops():
    sent: list[tuple[str, dict]] = []

    def caller(who):
        async def call(name, args):
            sent.append((name, args))
            return who if name == "whoami" else {"id": "m1"}

        return call

    asyncio.run(sp.post(caller({"id": "selftest", "tier": "local"}), "hello"))
    assert sent == [("whoami", {}), ("send", {"room": "#ops", "text": "hello"})]
    for who in (
        {"id": "ayman", "tier": "owner"},
        {"id": "selftest", "tier": "public"},
        {"id": "other", "tier": "local"},
    ):
        sent.clear()
        with pytest.raises(PermissionError):
            asyncio.run(sp.post(caller(who), "hello"))
        assert [n for n, _ in sent] == ["whoami"]  # nothing was sent


def test_post_main_dry_run_url_and_token_rules(tmp_path, monkeypatch, capsys):
    f = tmp_path / "r"
    f.write_text("dod-check PASS\n")
    monkeypatch.delenv("HUB_TOKEN_SELFTEST", raising=False)
    assert sp.main([str(f), "--dry-run"]) == 0 and "dod-check PASS" in capsys.readouterr().out
    assert sp.main([str(f)]) == 2 and "HUB_TOKEN_SELFTEST" in capsys.readouterr().err
    monkeypatch.setenv("HUB_TOKEN_SELFTEST", "t")
    assert sp.main([str(f), "--url", "http://evil.example.com"]) == 2
    f.write_text("garbage line here\n")
    assert sp.main([str(f), "--dry-run"]) == 2


# ------------------------------------------------------------------ the LaunchAgent + installer
def installer(tmp_path, *args):
    agents = tmp_path / "agents"
    bin_ = tmp_path / "ibin"
    bin_.mkdir(exist_ok=True)
    fake_launchctl.install(bin_ / "launchctl", tmp_path / "lcstate", tmp_path / "ilog")
    (bin_ / "security").write_text(f'#!/bin/sh\n[ -f "{tmp_path}/nokey" ] && exit 44\nexit 0\n')
    for f in bin_.iterdir():
        f.chmod(0o755)
    env = {
        **os.environ,
        "AGENTS_DIR": str(agents),
        "LAUNCHCTL": str(bin_ / "launchctl"),
        "SECURITY": str(bin_ / "security"),
        "HOME": str(tmp_path),
    }
    r = subprocess.run(
        ["bash", str(ROOT / "integrations" / "launchd" / "install-selftest.sh"), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return r, agents


def test_installer_without_flags_prints_the_commands_and_changes_nothing(tmp_path):
    r, agents = installer(tmp_path)
    assert r.returncode == 0
    assert (
        "prod.sh hub agent create selftest" in r.stdout
        and "--scopes hub:read,hub:send,hub:tasks" in r.stdout
    )
    assert (
        "--tier local" in r.stdout
        and "security add-generic-password -a selftest -s agent-hub-selftest" in r.stdout
    )
    assert not agents.exists() and not (tmp_path / "ilog").exists()  # no plist, no launchctl call
    assert not (tmp_path / "Library").exists()


def test_the_plist_runs_at_0430_with_no_keepalive_and_loads_and_unloads(tmp_path):
    r, agents = installer(tmp_path, "--load")
    assert r.returncode == 0, r.stderr
    d = plistlib.loads((agents / "com.agent-infra.selftest.plist").read_bytes())
    assert d["StartCalendarInterval"] == {"Hour": 4, "Minute": 30}
    assert "KeepAlive" not in d and d["RunAtLoad"] is False
    assert d["ProgramArguments"] == [  # started through ops/job.py, which notes the run; exit 1 (a red line) is a run too
        str(ROOT / ".venv" / "bin" / "python"), str(ROOT / "ops" / "job.py"), "selftest", "--every", "26h",
        "--ok", "0,1", "--", "/bin/bash", str(ROOT / "scripts" / "selftest.sh"),
    ]  # fmt: skip
    assert (
        "ahk_" not in (agents / "com.agent-infra.selftest.plist").read_text()
    )  # no secret in a plist
    log = (tmp_path / "ilog").read_text()
    assert "bootstrap" in log and "com.agent-infra.selftest.plist" in log
    r, _ = installer(tmp_path, "--uninstall")
    assert r.returncode == 0 and not (agents / "com.agent-infra.selftest.plist").exists()
    (tmp_path / "nokey").write_text("")
    r, _ = installer(tmp_path, "--load")
    assert r.returncode == 0 and "no Keychain item" in r.stderr  # warns, still loads
    assert installer(tmp_path, "--bogus")[0].returncode == 2


def test_an_existing_snapshot_directory_is_never_chmoded(rig):
    d = rig.tmp / "shared" / "selftest"
    d.mkdir(parents=True)
    d.chmod(0o755)  # e.g. a shared directory chosen by the operator
    (rig.bin / "dod").write_text('#!/bin/sh\necho \'{"checks": [], "exit": 0}\'\n')
    r = rig.run(AGENT_INFRA_DATA=str(rig.tmp / "shared"))
    assert r.returncode == 0, r.stdout + r.stderr
    assert (d / "last-dod.json").exists() and stat.S_IMODE(d.stat().st_mode) == 0o755


def test_the_task_check_waits_for_a_restarting_hub_and_gives_up_in_time(monkeypatch):
    spec = importlib.util.spec_from_file_location("st_task", ROOT / "scripts" / "selftest_task.py")
    assert spec and spec.loader
    task = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(task)
    asked: list[str] = []
    clock = [0.0]
    down = [3]

    class Ok:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def urlopen(url, timeout):
        asked.append(url)
        if down[0]:
            down[0] -= 1
            raise OSError("refused")
        return Ok()

    def sleep(s):
        clock[0] += s

    monkeypatch.setattr(task.urllib.request, "urlopen", urlopen)
    how = {"sleep": sleep, "clock": lambda: clock[0]}
    assert task.wait_for_hub("http://127.0.0.1:1/mcp", 90, **how) is True
    assert asked == ["http://127.0.0.1:1/healthz"] * 4
    down[0] = 10**6
    assert task.wait_for_hub("http://127.0.0.1:1/mcp", 10, **how) is False


@pytest.mark.parametrize("failed, slept, said", [(True, 600, True), (True, 0, False), (False, 600, False)])  # fmt: skip
def test_a_failure_during_sleep_is_said_to_be_one(rig, failed, slept, said):
    probe = rig.tmp / "slept"  # first call 0, then `slept`
    probe.write_text(
        f"#!/bin/sh\nif [ -e {probe}.seen ]; then echo {slept}; else : > {probe}.seen; echo 0; fi\n"
    )
    probe.chmod(0o755)
    if failed:
        rig.fail("tsx")
    r = rig.run(SLEPT=str(probe))
    assert r.returncode == (1 if failed else 0), r.stdout + r.stderr
    posted = rig.posted.read_text()
    assert ("ran-during-sleep NOTE" in posted) is said
    assert posted.count("FAIL") == int(failed)  # sleep is never one more failure


def test_the_summary_says_sleep_without_counting_it():
    results = "dod-check FAIL\nbackup-drill PASS\nran-during-sleep NOTE\n"
    items = sp.parse_results(results)
    assert items == [("dod-check", False), ("backup-drill", True)]
    text = sp.compose(items, slept=True)
    assert "FAIL (1/2)" in text and text.endswith(" · ran during sleep")
    assert "sleep" not in sp.compose(items)


def test_stale_and_retired_are_said_in_the_line_and_never_make_it_red():
    results = "dod-check PASS\nbackup-drill PASS\nSTALE 8\nRETIRED 3\n"
    items = sp.parse_results(results)
    assert items == [("dod-check", True), ("backup-drill", True)]  # counts are not items
    text = sp.compose(
        items, datetime(2026, 12, 17, 10, 30, tzinfo=UTC), counts=sp.parse_counts(results)
    )
    assert "PASS (2/2)" in text and text.endswith("· stale: 8 · retired: 3")
    assert "stale" not in sp.compose(items, counts=sp.parse_counts("dod-check PASS\nSTALE 0\n"))
    with pytest.raises(ValueError):
        sp.parse_results("dod-check PASS\nSTALE lots\n")


def test_a_missing_way_in_without_the_hub_fails_its_own_line(rig):
    """`apply` without --ssh / --vnc removes the forward silently; the exposure check alone still passes."""
    rig.fail("fallback")
    r = rig.run()
    assert r.returncode == 1
    lines = rig.posted.read_text().splitlines()
    assert "fallback-access FAIL" in lines and "funnel-exposure PASS" in lines
    assert any(c.startswith("fallback check --require-ssh --require-vnc ") for c in rig.calls())


def test_a_parked_line_says_so_and_does_not_make_the_run_red(tmp_path):
    import sqlite3

    items = [("redteam-due", False), ("dod-check", True)]
    when = datetime(2027, 1, 5, 4, 30, tzinfo=UTC)
    plain = sp.compose(items, when)
    assert "FAIL (1/2) redteam-due FAIL" in plain
    said = sp.compose(items, when, parked=frozenset({"redteam-due", "dod-check"}))
    assert said.endswith("PASS (1/1) redteam-due PARKED · dod-check PASS")  # what passes stays said
    (tmp_path / "hub").mkdir()
    con = sqlite3.connect(tmp_path / "hub" / "hub.db")
    con.execute("CREATE TABLE hub_state(key TEXT PRIMARY KEY, value TEXT)")
    con.execute(
        "INSERT INTO hub_state VALUES ('parked:redteam-due', '{\"until\": \"2027-02-01\"}')"
    )
    con.commit()
    con.close()
    assert sp.parked_lines(tmp_path, when) == {"redteam-due"}
    assert sp.parked_lines(tmp_path, datetime(2027, 2, 1, tzinfo=UTC)) == set()
    assert sp.parked_lines(tmp_path / "nothing", when) == set()


@pytest.mark.parametrize("says, runs", [("WAKE-DRILL on", True), ("WAKE-DRILL practice", False)])
def test_after_an_update_the_line_says_it_and_the_wake_drill_runs_only_switched_on(
    tmp_path, says, runs
):
    rig = Rig(tmp_path)
    rig.tool("wake")
    (tmp_path / "bin" / "wake").chmod(0o755)
    noted = tmp_path / "bin" / "versions"
    noted.write_text(f"#!/bin/sh\nprintf 'UPDATED claude\\n{says}\\n'\n")
    noted.chmod(0o755)
    r = rig.run(VERSIONS=str(noted), WAKE_DRILL=str(tmp_path / "bin" / "wake"))
    assert r.returncode == 0, r.stdout + r.stderr
    posted = rig.posted.read_text()
    assert "UPDATED claude" in posted and ("team-wake-drill PASS" in posted) is runs
    assert ("would run the wake drill" in r.stdout) is not runs
