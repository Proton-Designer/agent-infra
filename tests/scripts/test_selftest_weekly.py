"""SELFTEST-EXERCISE: scripts/selftest_weekly.py (who is probed, when the team is busy, the probe round trip), weekly-drills.sh,
weekly-probe.sh and install-weekly.sh, with fakes only: a temp hub db from the real migrations, a loopback fake hub, fake drills."""

from __future__ import annotations

import json
import os
import plistlib
import sqlite3
import subprocess
import threading
from datetime import UTC, date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from tests.scripts import fake_launchctl
from tests.scripts.test_dod_check import ROOT, add_agent, dm_room, load, make_db, ts

sw = load("selftest_weekly", "selftest_weekly.py")
NOW = datetime.now(UTC)


@pytest.fixture(autouse=True)
def _now_per_test():
    """`busy` reads the real clock in a subprocess and only counts the last 10 minutes: NOW is each test's, not the import's."""
    global NOW
    NOW = datetime.now(UTC)


def stamp(minutes: float = 0.0, days: float = 0.0) -> str:
    return (
        (NOW - timedelta(minutes=minutes, days=days))
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def agent(con, id, *, kind="claude_code", beat_min=5.0, lifecycle="permanent", revoked=None):
    add_agent(con, id, kind=kind, lifecycle=lifecycle, revoked=revoked)
    con.execute("UPDATE presence SET heartbeat_at=? WHERE agent_id=?", (stamp(beat_min), id))


def team(con, tid, status, members):
    con.execute(
        "INSERT INTO teams(id, name, host, status, created_at, updated_at) VALUES (?,?,?,?,?,?)",
        (tid, tid, "mini", status, ts(30), ts(30)),
    )
    for m in members:
        con.execute(
            "INSERT INTO team_members(team_id, agent_id, role_title, model, added_at) VALUES (?,?,?,?,?)",
            (tid, m, "engineer", "x", ts(30)),
        )


@pytest.fixture
def world(tmp_path):
    path = tmp_path / "hub.db"
    con = make_db(path)
    for a, k in (("ayman", "human"), ("system", "system")):
        con.execute(
            "INSERT OR IGNORE INTO agents(id, kind, lifecycle, trust_tier, created_at) VALUES (?,?,?,?,?)",
            (a, k, "permanent", "local", ts(60)),
        )
    agent(con, "selftest", kind="sdk_worker")
    yield path, con
    con.close()


# ------------------------------------------------------------------ who is probed
def test_the_probe_goes_to_live_agents_of_running_teams_and_the_named_ones_only(world):
    path, con = world
    for a in (
        "run-eng",
        "paused-eng",
        "idle-eng",
        "done-eng",
        "jarvis-orch",
        "librarian",
        "team-provisioner-mac",
    ):
        agent(con, a, beat_min=300 if a == "idle-eng" else 5)
    agent(con, "gone", beat_min=5, revoked=stamp())
    agent(con, "voice-agent", kind="voice")
    agent(con, "spectre", kind="spectre")
    agent(con, "oauth-claude-ai-1", kind="claude_app")
    agent(con, "brain-svc", kind="claude_code")  # plumbing
    agent(con, "session-1", lifecycle="session")
    team(con, "t1", "running", ["run-eng", "idle-eng", "done-eng"])
    team(con, "t2", "paused", ["paused-eng"])
    team(con, "t3", "running", ["gone", "session-1"])
    con.execute(
        "INSERT INTO rooms(id, kind, name, created_by, created_at) VALUES ('r','group','r','x','t')"
    )
    room = dm_room(con, "selftest", "done-eng")  # done-eng already had a round trip
    for who in ("done-eng", "selftest"):
        con.execute(
            "INSERT INTO messages(id, room_id, sender_id, kind, body, created_at) VALUES (?,?,?,?,?,?)",
            (f"old-{who}", room, who, "text", "hi", stamp(days=1)),
        )
    con.commit()
    who, skipped = sw.pick(path, NOW)
    assert who == [
        "jarvis-orch",
        "librarian",
        "run-eng",
    ]  # a provisioner is a supervisor: no DM, ever
    assert skipped == {
        "idle-eng": "not live",
        "done-eng": "has a round trip already",
        "paused-eng": "its team is not running",
    }
    for never in (
        "team-provisioner-mac",
        "voice-agent",
        "spectre",
        "oauth-claude-ai-1",
        "gone",
        "brain-svc",
        "session-1",
        "selftest",
    ):
        assert never not in who and never not in skipped


def test_busy_names_a_busy_member_agent_or_working_task_and_ignores_old_signs(world):
    path, con = world
    assert sw.busy(path, NOW) is None
    agent(con, "eng", beat_min=1)
    team(con, "t1", "running", ["eng"])
    con.execute(
        "INSERT INTO team_member_state(team_id, agent_id, state, reported_at) VALUES ('t1','eng','busy',?)",
        (stamp(60),),
    )
    con.commit()
    assert sw.busy(path, NOW) is None  # an hour old: not now
    con.execute("UPDATE team_member_state SET reported_at=?", (stamp(2),))
    con.commit()
    assert sw.busy(path, NOW) == "a team member is busy"
    con.execute("UPDATE team_member_state SET state='idle'")
    con.execute("UPDATE presence SET status='busy' WHERE agent_id='eng'")
    con.commit()
    assert sw.busy(path, NOW) == "an agent is busy"
    con.execute("UPDATE presence SET status='idle'")
    con.execute(
        "INSERT INTO messages(id, room_id, sender_id, kind, body, created_at) VALUES ('mt','room-general','eng','task','x',?)",
        (stamp(2),),
    )
    con.execute(
        "INSERT INTO tasks(message_id, updated_at, state) VALUES ('mt', ?, 'working')", (stamp(2),)
    )
    con.commit()
    assert sw.busy(path, NOW) == "a task is being worked on"
    con.execute("UPDATE tasks SET state='completed'")
    con.commit()
    assert sw.busy(path, NOW) is None
    # Ayman is in a session: a message from him in the last 30 min, or his console presence
    con.execute(
        "INSERT INTO messages(id, room_id, sender_id, kind, body, created_at) VALUES ('am','room-general','ayman','text','x',?)",
        (stamp(45),),
    )
    con.commit()
    assert sw.busy(path, NOW) is None  # 45 min ago: not active
    con.execute("UPDATE messages SET created_at=? WHERE id='am'", (stamp(10),))
    con.commit()
    assert sw.busy(path, NOW) == "Ayman is active"
    con.execute("UPDATE messages SET created_at=? WHERE id='am'", (stamp(300),))
    con.execute(
        "INSERT OR REPLACE INTO presence(agent_id, status, heartbeat_at) VALUES ('ayman','idle',?)",
        (stamp(5),),
    )
    con.commit()
    assert sw.busy(path, NOW) == "Ayman is active"


# ------------------------------------------------------------------ the round trip against a fake hub
class FakeHub:
    """A loopback hub: stores the probe DM like the real one (returns its id and seq) and then behaves per agent: `answer` replies,
    `read` moves the read cursor past it, `displayed` reports it displayed, `acked` acks it; anyone else leaves it alone."""

    def __init__(self, db: Path, answer=(), read=(), displayed=(), acked=()) -> None:
        self.db, self.got = db, []
        self.answer, self.read, self.displayed, self.acked = (
            set(answer),
            set(read),
            set(displayed),
            set(acked),
        )
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                n = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(n))
                who = self.path.split("/")[3]
                outer.got.append((self.path, self.headers.get("Authorization"), body))
                room, mid = f"dm-selftest-{who}", f"probe-{who}"
                con = sqlite3.connect(outer.db)
                con.execute("PRAGMA busy_timeout=5000")
                cur = con.execute(
                    "INSERT INTO messages(id, room_id, sender_id, kind, body, created_at) VALUES (?,?,?,?,?,?)",
                    (mid, room, "selftest", "text", body["body"], sw.iso(datetime.now(UTC))),
                )
                seq = cur.lastrowid
                if who in outer.answer:
                    con.execute(
                        "INSERT INTO messages(id, room_id, sender_id, kind, body, created_at) VALUES (?,?,?,?,?,?)",
                        (f"ans-{who}", room, who, "text", "ok", sw.iso(datetime.now(UTC))),
                    )
                if who in outer.read:
                    con.execute(
                        "UPDATE members SET last_read_seq=? WHERE room_id=? AND agent_id=?",
                        (seq, room, who),
                    )
                if who in outer.displayed:
                    con.execute(
                        "INSERT INTO hub_state(key, value, updated_at) VALUES (?,?,?)",
                        (f"displayed:{who}", json.dumps([mid]), sw.iso(datetime.now(UTC))),
                    )
                if who in outer.acked:
                    con.execute(
                        "INSERT INTO acks(message_id, agent_id, at) VALUES (?,?,?)",
                        (mid, who, sw.iso(datetime.now(UTC))),
                    )
                con.commit()
                con.close()
                self.send_response(201)
                self.end_headers()
                self.wfile.write(json.dumps({"id": mid, "seq": seq}).encode())

            def log_message(self, *a):
                pass

        self.srv = HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_port}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()


def probe_world(world):
    path, con = world
    for a in ("alice", "bob"):
        agent(con, a)
        dm_room(con, "selftest", a)
    team(con, "t1", "running", ["alice", "bob"])
    con.commit()
    return path


def test_the_probe_says_no_reply_is_needed_and_counts_a_reply_or_a_read_but_not_silence(
    world, tmp_path, monkeypatch
):
    path, con = world
    for a in ("alice", "bob", "carol", "dave"):
        agent(con, a)
        dm_room(con, "selftest", a)
    team(con, "t1", "running", ["alice", "bob", "carol", "dave"])
    con.commit()
    monkeypatch.setenv("HUB_TOKEN_SELFTEST", "ahk_TESTTOKEN_do_not_leak_123")
    hub = FakeHub(path, answer={"alice"}, read={"bob"})  # carol and dave never touch it
    try:
        rc = sw.probe(path, hub.url, 1.0, False, tmp_path / "ev")
    finally:
        hub.close()
    assert rc == 1  # carol and dave: delivered but never read
    assert sorted(p for p, _, _ in hub.got) == [
        f"/v1/dm/{a}/messages" for a in ("alice", "bob", "carol", "dave")
    ]
    assert {b["body"] for _, _, b in hub.got} == {sw.PROBE_TEXT}  # fixed, content-free
    assert "No reply" in sw.PROBE_TEXT and "reply to this" not in sw.PROBE_TEXT.lower()
    assert all(a == "Bearer ahk_TESTTOKEN_do_not_leak_123" for _, a, _ in hub.got)
    [ev] = list((tmp_path / "ev").glob("roundtrip-probe-*.txt"))
    lines = ev.read_text().splitlines()
    assert lines[0] == "RESULT: FAIL"
    assert {"alice replied", "bob read", "carol unread", "dave unread"} <= set(lines)
    assert "ahk_" not in ev.read_text()


def test_displayed_acked_or_read_each_prove_the_probe_was_read_and_all_of_them_pass(
    world, tmp_path, monkeypatch
):
    path, con = world
    for a in ("alice", "bob", "carol"):
        agent(con, a)
        dm_room(con, "selftest", a)
    team(con, "t1", "running", ["alice", "bob", "carol"])
    con.commit()
    monkeypatch.setenv("HUB_TOKEN_SELFTEST", "tok")
    hub = FakeHub(path, read={"alice"}, displayed={"bob"}, acked={"carol"})
    try:
        assert sw.probe(path, hub.url, 0.0, True, tmp_path / "ev") == 0  # dry run sends nothing
        assert hub.got == [] and not (tmp_path / "ev").exists()
        assert sw.probe(path, hub.url, 10.0, False, tmp_path / "ev") == 0
    finally:
        hub.close()
    [ev] = list((tmp_path / "ev").glob("roundtrip-probe-*.txt"))
    lines = ev.read_text().splitlines()
    assert lines[0] == "RESULT: PASS" and {"alice read", "bob read", "carol read"} <= set(lines)


def test_nobody_to_probe_is_not_a_failure_no_token_is_exit_2_and_the_url_must_be_safe(
    world, tmp_path, monkeypatch
):
    path, _ = world
    monkeypatch.setenv("HUB_TOKEN_SELFTEST", "tok")
    assert sw.probe(path, "http://127.0.0.1:1", 0.0, False, tmp_path / "ev") == 0
    path = probe_world(world)
    monkeypatch.delenv("HUB_TOKEN_SELFTEST")
    assert sw.probe(path, "http://127.0.0.1:1", 0.0, False, tmp_path / "ev") == 2
    for bad in ("http://evil.example.com", "ftp://127.0.0.1"):
        with pytest.raises(SystemExit):
            sw.check_url(bad)
    assert sw.check_url("https://hub.example.com/") == "https://hub.example.com"


# ------------------------------------------------------------------ weekly-drills.sh
class DrillRig:
    def __init__(self, tmp: Path) -> None:
        self.tmp, self.log = tmp, tmp / "log"
        self.bin = tmp / "bin"
        self.bin.mkdir()
        for name in ("neo4j", "restart", "post", "busy_yes", "busy_no", "security"):
            (self.bin / name).write_text("")
        w = lambda name, body: (  # noqa: E731
            (self.bin / name).write_text("#!/bin/sh\n" + body),
            (self.bin / name).chmod(0o755),
        )
        w(
            "neo4j",
            f'echo "neo4j $*" >> "{self.log}"\n[ -f "{tmp}/fail_neo4j" ] && exit 1\nexit 0\n',
        )
        w(
            "restart",
            f'echo "restart $* self=$DRILL_SELF_LABEL" >> "{self.log}"\n[ -f "{tmp}/fail_restart" ] && exit 1\nexit 0\n',
        )
        w("wake", f'echo "wake" >> "{self.log}"\n[ -f "{tmp}/fail_wake" ] && exit 1\nexit 0\n')
        w("post", f'cp "$1" "{tmp}/posted"\nexit 0\n')
        w("busy_yes", 'echo "a team member is busy"\nexit 0\n')
        w("busy_no", "echo quiet\nexit 3\n")
        w("security", f'[ -f "{tmp}/no_keychain" ] && exit 44\necho tok\n')

    def run(self, busy: str, **env: str) -> subprocess.CompletedProcess[str]:
        e = {
            **os.environ, "NEO4J_DRILL": str(self.bin / "neo4j"), "RESTART_DRILL": str(self.bin / "restart"),
            "WAKE_DRILL": str(self.bin / "wake"),
            "BUSY": str(self.bin / busy), "POST": str(self.bin / "post"), "SECURITY": str(self.bin / "security"),
            "CAFFEINATE": "", "DRILL_DAY": "05", "AGENT_INFRA_DATA": str(self.tmp / "data"), **env,
        }  # fmt: skip
        e.pop("HUB_TOKEN_SELFTEST", None)
        return subprocess.run(
            ["bash", str(ROOT / "scripts" / "weekly-drills.sh")],
            env=e,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []


@pytest.fixture
def drills(tmp_path):
    return DrillRig(tmp_path)


def test_a_quiet_night_runs_both_drills_in_order_and_never_boots_out_its_own_job(drills):
    r = drills.run("busy_no")
    assert r.returncode == 0, r.stdout + r.stderr
    assert drills.calls() == [
        "neo4j --yes",
        "restart --yes self=com.agent-infra.weekly-drills com.agent-infra.weekly-probe com.agent-infra.selftest",
        "wake",
    ]
    assert (drills.tmp / "posted").read_text() == (
        "neo4j-drill PASS\nrestart-drill PASS\nteam-wake-drill PASS\n"
    )


def test_a_busy_team_skips_the_restart_drill_says_why_and_the_graph_drill_still_runs(drills):
    r = drills.run("busy_yes")
    assert r.returncode == 0  # a skip is not a failure
    assert drills.calls() == ["neo4j --yes", "wake"]  # the restart drill never started
    assert "restart drill SKIPPED: a team member is busy" in r.stdout
    assert (drills.tmp / "posted").read_text() == "neo4j-drill PASS\nteam-wake-drill PASS\n"


def test_a_failed_drill_fails_the_run_and_is_posted_and_a_missing_token_is_exit_2(drills):
    (drills.tmp / "fail_neo4j").write_text("")
    r = drills.run("busy_no")
    assert (
        r.returncode == 1
        and (drills.tmp / "posted").read_text()
        == "neo4j-drill FAIL\nrestart-drill PASS\nteam-wake-drill PASS\n"
    )
    (drills.tmp / "no_keychain").write_text("")
    drills.log.unlink()
    r = drills.run("busy_no")
    assert r.returncode == 2 and drills.calls() == []


def test_the_restart_drill_never_boots_out_the_job_that_runs_it():
    """drill-restart.sh with DRILL_SELF_LABEL: that label is left out of the plan (positive control: without it, it is in the plan)."""
    import tempfile

    with tempfile.TemporaryDirectory() as d:
        agents = Path(d)
        for label in ("com.agent-infra.hub", "com.agent-infra.weekly-drills"):
            (agents / f"{label}.plist").write_text(
                "<plist><dict><key>KeepAlive</key><true/></dict></plist>"
            )
        base = {**os.environ, "AGENTS_DIR": str(agents), "LAUNCHCTL": "/usr/bin/false"}
        plain = subprocess.run(
            ["bash", str(ROOT / "scripts" / "drill-restart.sh"), "--dry-run"],
            env=base,
            capture_output=True,
            text=True,
        )
        own = subprocess.run(
            ["bash", str(ROOT / "scripts" / "drill-restart.sh"), "--dry-run"],
            env={**base, "DRILL_SELF_LABEL": "com.agent-infra.weekly-drills"},
            capture_output=True,
            text=True,
        )
    assert "com.agent-infra.weekly-drills" in plain.stdout
    assert "com.agent-infra.weekly-drills" not in own.stdout and "com.agent-infra.hub" in own.stdout


# ------------------------------------------------------------------ the LaunchAgents + installer
def installer(tmp_path, *args):
    agents, bin_ = tmp_path / "agents", tmp_path / "ibin"
    bin_.mkdir(exist_ok=True)
    fake_launchctl.install(bin_ / "launchctl", tmp_path / "lcstate", tmp_path / "ilog")
    (bin_ / "security").write_text("#!/bin/sh\nexit 0\n")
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
        ["bash", str(ROOT / "integrations" / "launchd" / "install-weekly.sh"), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return r, agents


def test_installer_prints_by_default_and_loads_two_weekly_jobs_with_no_keepalive(tmp_path):
    r, agents = installer(tmp_path)
    assert r.returncode == 0 and not agents.exists() and not (tmp_path / "ilog").exists()
    r, agents = installer(tmp_path, "--load")
    assert r.returncode == 0, r.stderr
    drills = plistlib.loads((agents / "com.agent-infra.weekly-drills.plist").read_bytes())
    probe = plistlib.loads((agents / "com.agent-infra.weekly-probe.plist").read_bytes())
    assert drills["StartCalendarInterval"] == {"Weekday": 0, "Hour": 4, "Minute": 0}  # Sunday 04:00
    assert probe["StartCalendarInterval"] == {
        "Weekday": 1,
        "Hour": 10,
        "Minute": 30,
    }  # Monday daytime: nobody is woken at night
    for d, script in ((drills, "weekly-drills.sh"), (probe, "weekly-probe.sh")):
        assert "KeepAlive" not in d and d["RunAtLoad"] is False
        assert d["ProgramArguments"] == [  # started through ops/job.py, which notes the run
            str(ROOT / ".venv" / "bin" / "python"), str(ROOT / "ops" / "job.py"), script.removesuffix(".sh"),
            "--every", "7d", "--", "/bin/bash", str(ROOT / "scripts" / script),
        ]  # fmt: skip
    r, _ = installer(tmp_path, "--uninstall")
    assert r.returncode == 0 and not list(agents.glob("*.plist"))


@pytest.mark.guard
def test_the_prod_deploy_repoints_the_new_jobs_like_the_daily_self_test():
    text = (ROOT / "scripts" / "prod.sh").read_text()
    assert "EXTRAS=(team-supervisor librarian hub-node selftest weekly-drills weekly-probe)" in text


# ------------------------------------------------------------------ fail closed, monthly, probe evidence in dod-check
def test_the_busy_check_answers_quiet_only_with_exit_3_and_cannot_tell_is_not_quiet(
    world, tmp_path
):
    path, con = world
    py = ROOT / ".venv" / "bin" / "python"
    run = lambda db: subprocess.run(  # noqa: E731
        [str(py) if py.exists() else "python3", str(ROOT / "scripts" / "selftest_weekly.py"), "busy", "--db", str(db)],
        capture_output=True, text=True, timeout=60,
    )  # fmt: skip
    r = run(path)
    assert (r.returncode, r.stdout.strip()) == (3, "quiet")
    gone = run(tmp_path / "nonexistent" / "x.db")  # no database
    assert (
        gone.returncode == 2
        and gone.stdout.startswith("cannot tell")
        and "Traceback" not in gone.stderr
    )
    bad = tmp_path / "bad.db"
    bad.write_text("not a database")
    assert run(bad).returncode == 2
    con.execute(
        "INSERT INTO agents(id, kind, lifecycle, trust_tier, created_at) VALUES ('w','claude_code','permanent','local','t')"
    )
    con.execute(
        "INSERT INTO presence(agent_id, status, heartbeat_at) VALUES ('w','busy',?)", (stamp(1),)
    )
    con.commit()
    assert run(path).returncode == 0  # busy


def test_the_reboot_drill_does_not_run_when_the_busy_check_cannot_tell_or_crashes(drills):
    """Positive control for the fail-open bug: a crash exits 1, which used to read as 'quiet' and ran the full-stack drill."""
    py = ROOT / ".venv" / "bin" / "python"
    real = f"{py if py.exists() else 'python3'} {ROOT / 'scripts' / 'selftest_weekly.py'} busy --db /nonexistent/x.db"
    r = drills.run("busy_no", BUSY=real)
    assert r.returncode == 0 and drills.calls() == [
        "neo4j --yes",
        "wake",
    ]  # the graph drill ran, the reboot drill did not
    assert "restart drill SKIPPED" in r.stdout and "cannot tell" in r.stdout
    drills.log.unlink()
    drills.bin.joinpath("busy_crash").write_text("#!/bin/sh\necho Traceback >&2\nexit 1\n")
    drills.bin.joinpath("busy_crash").chmod(0o755)
    assert drills.run("busy_crash").returncode == 0 and drills.calls() == ["neo4j --yes", "wake"]
    drills.bin.joinpath("busy_liar").write_text(
        "#!/bin/sh\necho nothing busy\nexit 3\n"
    )  # exit 3 without the word quiet
    drills.bin.joinpath("busy_liar").chmod(0o755)
    drills.log.unlink()
    assert drills.run("busy_liar").returncode == 0 and drills.calls() == ["neo4j --yes", "wake"]
    drills.log.unlink()
    r = drills.run("busy_no")  # a real quiet answer does run it
    assert drills.calls() == [
        "neo4j --yes",
        "restart --yes self=com.agent-infra.weekly-drills com.agent-infra.weekly-probe com.agent-infra.selftest",
        "wake",
    ]


def test_the_reboot_drill_is_monthly_the_graph_drill_weekly(drills):
    r = drills.run("busy_no", DRILL_DAY="15")
    assert drills.calls() == ["neo4j --yes", "wake"] and "not due" in r.stdout
    drills.log.unlink()
    drills.run("busy_no", DRILL_DAY="07")  # the first Sunday of a month is day 1..7
    assert [c.split()[0] for c in drills.calls()] == ["neo4j", "restart", "wake"]
    drills.log.unlink()
    drills.run("busy_no", DRILL_DAY="08")
    assert [c.split()[0] for c in drills.calls()] == ["neo4j", "wake"]


@pytest.mark.parametrize(
    "line, skipped",
    [(0, True), (-1, False), (7, False), ("skip please\n", False), ("", False), (None, False)],
)
def test_the_reboot_drill_is_skipped_once_only_for_todays_date(drills, line, skipped):
    if isinstance(line, int):  # days from today
        line = f"{date.today() + timedelta(days=line):%Y-%m-%d}\n"
    if line is not None:
        flag = drills.tmp / "data" / "run" / "restart-drill.skip"
        flag.parent.mkdir(parents=True)
        flag.write_text(line)
    r = drills.run("busy_no")
    assert r.returncode == 0, r.stdout + r.stderr
    ran = [c.split()[0] for c in drills.calls()]
    assert ran == (["neo4j", "wake"] if skipped else ["neo4j", "restart", "wake"])
    assert ("skipped once on Ayman's word" in r.stdout) is skipped


def test_drill_restart_leaves_the_named_jobs_and_any_running_scheduled_job_alone():
    import tempfile

    with tempfile.TemporaryDirectory() as d:
        agents = Path(d)
        for label in ("hub", "selftest", "weekly-drills", "weekly-probe"):
            (agents / f"com.agent-infra.{label}.plist").write_text(
                "<plist><dict><key>KeepAlive</key><true/></dict></plist>"
            )
        base = {**os.environ, "AGENTS_DIR": str(agents), "LAUNCHCTL": "/usr/bin/false"}

        def run(env):
            return subprocess.run(
                ["bash", str(ROOT / "scripts" / "drill-restart.sh"), "--dry-run"],
                env=env,
                capture_output=True,
                text=True,
            ).stdout

        assert all(
            f"com.agent-infra.{x}" in run(base)
            for x in ("selftest", "weekly-drills", "weekly-probe")
        )
        own = run(
            {
                **base,
                "DRILL_SELF_LABEL": "com.agent-infra.weekly-drills com.agent-infra.weekly-probe com.agent-infra.selftest",
            }
        )
        assert "com.agent-infra.hub" in own
        assert not any(
            f"com.agent-infra.{x}" in own for x in ("selftest", "weekly-drills", "weekly-probe")
        )


def test_dod_check_counts_a_read_probe_as_the_round_trip_and_the_reboot_window_is_35_days(
    world, tmp_path
):
    from tests.scripts.test_dod_check import dod

    path, con = world
    agent(con, "reader")
    agent(con, "other")
    for a in ("reader", "other"):
        dm_room(con, "selftest", a)
        con.execute(
            "INSERT INTO messages(id, room_id, sender_id, kind, body, created_at) VALUES (?,?,?,?,?,?)",
            (f"probe-{a}", f"dm-selftest-{a}", "selftest", "text", "probe", stamp(10)),
        )
        con.execute(
            "INSERT INTO tokens(id, agent_id, hash, created_at) VALUES (?,?,?,?)",
            (f"t-{a}", a, a[0] * 64, stamp(60)),
        )
    con.commit()
    ev = tmp_path / "drills"
    ev.mkdir()
    (ev / "roundtrip-probe-2026-12-17T180000Z.txt").write_text(
        "RESULT: FAIL\nreader read\nother unread\nghost replied extra words\n"
    )
    now = datetime.now(UTC)
    ok = dod.probed_ok(ev, now)
    assert ok == {"reader"}  # `read`/`replied` lines only; unread and junk lines are not
    old = ev / "roundtrip-probe-2020-01-01T000000Z.txt"
    old.write_text("old read\n")
    os.utime(old, (0, 0))
    assert "old" not in dod.probed_ok(ev, now)  # older than the window
    agents, kinds = dod.load_agents(path, now, set())
    got = {c.name: c for c in dod.check_agents(agents, kinds, now, probed=ok)}
    assert got["reader"].status == "PASS" and "probe delivered and read" in got["reader"].detail
    assert (
        got["other"].status == "WARN"
    )  # received a DM, never read it: half a round trip, as before
    assert dod.RESTART_DRILL_MAX_AGE_DAYS == 35.0
    src = (ROOT / "scripts" / "dod_check.py").read_text()
    assert (
        "max(o.max_age_days, RESTART_DRILL_MAX_AGE_DAYS)" in src
    )  # the reboot drill's window, wired in
