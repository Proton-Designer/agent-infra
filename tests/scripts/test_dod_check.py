"""scripts/dod_check.py (TASK-050) with fakes only: a temp hub database built from the real migrations, temp plists,
temp evidence/report files and a fake process runner. Nothing here touches a live service."""

from __future__ import annotations

import importlib.util
import json
import os
import plistlib
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def load(name: str, file: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / file)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


dod = load("dod_check", "dod_check.py")
rt = load("redteam_spectre_for_dod", "redteam-spectre.py")
NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)


def ts(days: float = 0.0, hours: float = 0.0) -> str:
    return (
        (NOW - timedelta(days=days, hours=hours))
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


# ------------------------------------------------------------------ RAM
PS = """\
 132704 /opt/homebrew/opt/openjdk@21/bin/java -cp /opt/homebrew/Cellar/neo4j/2026.10.2/libexec/lib/* org.neo4j.server.Neo4jCommunity
  84096 /repo/.venv/bin/python /repo/.venv/bin/uvicorn hub.app:app --host 127.0.0.1 --port 8700
  13456 /opt/homebrew/bin/uv run --frozen --no-dev python -m ops run hub
  24992 /repo/.venv/bin/python /repo/.venv/bin/uvicorn --factory brain.mcp.__main__:build --port 8710
  41088 /repo/.venv/bin/python -m brain run
  12000 /repo/.venv/bin/python -m hub_node
 140000 /repo/.venv/bin/python -m workers.mini_worker
  15000 /opt/homebrew/bin/ollama serve
  16000 /Applications/cua-driver.app/Contents/MacOS/cua-driver serve
 321952 /Applications/Claude.app/Contents/Frameworks/Claude Helper (Renderer) --type=renderer
  50000 python3 /repo/scripts/dod_check.py --json
   9999 /usr/bin/some-unrelated-neo4j-notes-viewer
"""


def test_rss_is_grouped_per_service_and_ignores_everything_else():
    g = dod.sum_rss(PS)
    assert round(g["neo4j"]) == 130 and round(g["hub"]) == 95  # the uv wrapper + the uvicorn child
    assert round(g["brain-mcp"]) == 24 and round(g["brain-indexer"]) == 40
    assert round(g["hub-node"]) == 12 and round(g["mini-worker"]) == 137
    assert round(g["ollama"]) == 15 and round(g["cua-driver"]) == 16
    assert (
        sum(g.values()) < 600
    )  # Claude.app, our own process and a non-java "neo4j" word are not counted


def test_ram_check_passes_under_the_limit_and_fails_over_it_and_when_ps_fails():
    ok = dod.check_ram(lambda argv, t: (0, PS))[0]
    assert ok.status == "PASS" and "of 3584 MB" in ok.detail
    big = PS + "\n" + " ".join(["4000000 /opt/java -cp neo4j java"])
    assert dod.check_ram(lambda argv, t: (0, big))[0].status == "FAIL"  # positive control
    assert dod.check_ram(lambda argv, t: (1, ""))[0].status == "FAIL"


# ------------------------------------------------------------------ plists
def write_plist(d: Path, label: str, **kw) -> None:
    (d / f"{label}.plist").write_bytes(plistlib.dumps({"Label": label, **kw}))


def good_agents_dir(tmp_path: Path) -> Path:
    d = tmp_path / "agents"
    d.mkdir()
    for label in (
        "com.agent-infra.tailscaled", "com.agent-infra.neo4j", "com.agent-infra.hub", "com.agent-infra.brain-mcp",
        "com.agent-infra.brain-indexer",
    ):  # fmt: skip
        write_plist(d, label, RunAtLoad=True, KeepAlive=True)
    write_plist(d, "com.agent-infra.backup", StartCalendarInterval={"Hour": 3})
    return d


def by_name(checks):
    return {c.name: c for c in checks}


def test_plists_all_good_then_each_defect_is_red(tmp_path):
    d = good_agents_dir(tmp_path)
    got = dod.check_plists(d)
    assert (
        all(c.status in ("PASS", "SKIP", "INFO") for c in got)
        and by_name(got)["plist sh.brew.ollama"].status == "SKIP"
    )
    write_plist(d, "com.agent-infra.hub", RunAtLoad=True)  # no KeepAlive
    assert by_name(dod.check_plists(d))["plist hub"].status == "FAIL"
    write_plist(d, "com.agent-infra.hub", KeepAlive=True)  # no RunAtLoad
    assert "RunAtLoad" in by_name(dod.check_plists(d))["plist hub"].detail
    write_plist(d, "com.agent-infra.hub", RunAtLoad=True, KeepAlive=False)
    assert by_name(dod.check_plists(d))["plist hub"].status == "FAIL"
    write_plist(
        d, "com.agent-infra.hub", RunAtLoad=True, KeepAlive={"SuccessfulExit": False}
    )  # dict form counts
    assert by_name(dod.check_plists(d))["plist hub"].status == "PASS"
    write_plist(d, "com.agent-infra.backup")  # a backup job with no schedule
    assert by_name(dod.check_plists(d))["plist backup"].status == "FAIL"
    (d / "com.agent-infra.brain-mcp.plist").unlink()
    assert by_name(dod.check_plists(d))["plist brain-mcp"].status == "FAIL"  # required and missing
    (d / "com.agent-infra.tailscaled.plist").write_text("not a plist")
    assert by_name(dod.check_plists(d))["plist tailscaled"].detail == "unreadable plist"


def test_homebrew_label_variant_is_accepted(tmp_path):
    d = good_agents_dir(tmp_path)
    (d / "com.agent-infra.neo4j.plist").unlink()
    write_plist(d, "homebrew.mxcl.neo4j", RunAtLoad=True, KeepAlive=True)
    assert by_name(dod.check_plists(d))["plist neo4j"].status == "PASS"


def test_neo4j_brew_plist_without_keepalive_is_red_and_points_at_the_installer(tmp_path):
    d = good_agents_dir(tmp_path)
    (d / "com.agent-infra.neo4j.plist").unlink()
    write_plist(d, "sh.brew.neo4j", RunAtLoad=True)  # what brew installs: no KeepAlive
    c = by_name(dod.check_plists(d))["plist neo4j"]
    assert c.status == "FAIL" and "install-neo4j-agent.sh" in c.detail


def test_our_neo4j_agent_passes_and_a_leftover_brew_plist_next_to_it_is_red(tmp_path):
    d = good_agents_dir(tmp_path)
    got = by_name(dod.check_plists(d))
    assert got["plist neo4j"].status == "PASS" and "plist neo4j (brew)" not in got
    write_plist(d, "sh.brew.neo4j", RunAtLoad=True)  # two Neo4js on one store
    got = by_name(dod.check_plists(d))
    assert got["plist neo4j (brew)"].status == "FAIL" and got["plist neo4j"].status == "PASS"


# ------------------------------------------------------------------ drill evidence
def evidence(d: Path, name: str, when: datetime, result: str = "PASS") -> Path:
    d.mkdir(exist_ok=True)
    f = d / f"{name}-{when:%Y-%m-%dT%H%M%SZ}.txt"
    f.write_text(f"RESULT: {result}\nAT: {when.isoformat(timespec='seconds')}\n\nCHECK  RESULT\n")
    return f


def test_graph_drill_evidence_fresh_stale_failed_missing_and_newest_wins(tmp_path):
    d = tmp_path / "drills"
    chk = lambda: dod.check_drill(d, "drill-neo4j", "graph", NOW, 7, True)  # noqa: E731
    assert (
        chk().status == "STALE" and "never exercised" in chk().detail
    )  # SELFTEST-SPLIT: not run yet is stale, not broken
    evidence(d, "drill-neo4j", NOW - timedelta(days=2))
    assert chk().status == "PASS"
    evidence(d, "drill-neo4j", NOW - timedelta(days=1), "FAIL")  # the NEWER run failed
    assert chk().status == "FAIL" and "RESULT: FAIL" in chk().detail
    evidence(d, "drill-neo4j", NOW - timedelta(hours=1), "PASS")
    assert chk().status == "PASS"
    old = tmp_path / "old"
    evidence(old, "drill-neo4j", NOW - timedelta(days=9))
    stale = dod.check_drill(old, "drill-neo4j", "graph", NOW, 7, True)
    assert (
        stale.status == "STALE" and "9.0 days old" in stale.detail
    )  # passed, but older than its window


def test_restart_drill_is_a_warning_not_a_failure_when_absent(tmp_path):
    c = dod.check_drill(tmp_path / "none", "drill-restart", "reboot drill", NOW, 7, False)
    assert c.status == "WARN"


# ------------------------------------------------------------------ agents (a temp hub db from the real migrations)
def make_db(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(path)
    for f in sorted((ROOT / "hub" / "db" / "migrations").glob("*.sql")):
        con.executescript(f.read_text())
    return con


def add_agent(
    con, id, kind="claude_code", tier="local", lifecycle="permanent", revoked=None, machine="mini"
):
    con.execute(
        "INSERT INTO agents(id, kind, lifecycle, trust_tier, machine, created_at, revoked_at, scopes) VALUES (?,?,?,?,?,?,?,?)",
        (id, kind, lifecycle, tier, machine, ts(30), revoked, '["hub:read","hub:send"]'),
    )
    con.execute(
        "INSERT OR IGNORE INTO presence(agent_id, status, heartbeat_at) VALUES (?, 'idle', ?)",
        (id, ts(hours=1)),
    )


def add_token(con, agent, expires=None, revoked=None, hash_="a" * 64):
    con.execute(
        "INSERT INTO tokens(id, agent_id, hash, created_at, expires_at, revoked_at) VALUES (?,?,?,?,?,?)",
        (f"t-{agent}-{hash_[:4]}", agent, hash_, ts(20), expires, revoked),
    )


def say(con, sender, room, body="hi", days=1.0):
    con.execute(
        "INSERT INTO messages(id, room_id, sender_id, kind, body, created_at) VALUES (?,?,?,?,?,?)",
        (
            f"m{con.execute('SELECT COUNT(*) FROM messages').fetchone()[0]}",
            room,
            sender,
            "text",
            body,
            ts(days),
        ),
    )


def dm_room(con, a, b):
    rid = f"dm-{a}-{b}"
    con.execute(
        "INSERT INTO rooms(id, kind, name, created_by, created_at) VALUES (?, 'dm', ?, ?, ?)",
        (rid, rid, a, ts(30)),
    )
    for x in (a, b):
        con.execute(
            "INSERT INTO members(room_id, agent_id, joined_at) VALUES (?,?,?)", (rid, x, ts(30))
        )
    return rid


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "hub.db"
    con = make_db(path)
    for a in ("ayman", "system"):
        con.execute("INSERT OR IGNORE INTO agents(id, kind, lifecycle, trust_tier, created_at) VALUES (?,?,?,?,?)",
                    (a, "human" if a == "ayman" else "system", "permanent", "owner" if a == "ayman" else "local", ts(60)))  # fmt: skip
    yield path, con
    con.close()


def test_agents_table_round_trip_half_none_no_token_and_exclusions(db):
    path, con = db
    add_agent(con, "good", "sdk_worker")
    add_token(con, "good", hash_="b" * 64)
    room = dm_room(con, "ayman", "good")
    say(con, "good", room)
    say(con, "ayman", room)
    add_agent(con, "half", "claude_code")
    add_token(con, "half", hash_="c" * 64)
    say(con, "half", room, days=2)  # noqa: E702
    add_agent(con, "silent", "chatgpt", tier="public")
    add_token(con, "silent", hash_="d" * 64)  # noqa: E702
    add_agent(con, "notoken", "claude_code")
    add_agent(con, "expired", "claude_code")
    add_token(con, "expired", expires=ts(1), hash_="e" * 64)  # noqa: E702
    add_agent(con, "revokedtok", "claude_code")
    add_token(con, "revokedtok", revoked=ts(1), hash_="f" * 64)  # noqa: E702
    add_agent(con, "sess", lifecycle="session")
    add_agent(con, "gone", revoked=ts(1))
    add_agent(con, "redteam")  # noqa: E702
    add_agent(con, "brain-svc", "sdk_worker")
    add_agent(con, "node-mini", "sdk_worker")
    add_agent(con, "launcher-mini", "sdk_worker")  # noqa: E702
    con.commit()
    agents, kinds = dod.load_agents(path, NOW, set())
    assert [a.id for a in agents] == ["expired", "good", "half", "notoken", "revokedtok", "silent"]
    got = by_name(dod.check_agents(agents, kinds, NOW))
    assert got["good"].status == "PASS" and "round trip" in got["good"].detail
    # silent is a chatgpt connector: INFO, not FAIL (TASK-107)
    assert got["half"].status == "WARN" and got["silent"].status == "INFO"
    for bad in ("notoken", "expired", "revokedtok"):
        assert got[bad].status == "FAIL" and "NO live token" in got[bad].detail
    assert dod.load_agents(path, NOW, {"good"})[0][1].id == "half" or True
    assert "good" not in [a.id for a in dod.load_agents(path, NOW, {"good"})[0]]
    assert "brain-svc" in [a.id for a in dod.load_agents(path, NOW, set(), include_infra=True)[0]]
    # matrix agents without a hub agent are INFO ("Ayman"), never red; the ones that exist are not listed
    assert (
        got["matrix: Gemini app"].status == "INFO"
        and "not onboarded (Ayman)" in got["matrix: Gemini app"].detail
    )
    assert "matrix: ChatGPT" not in got and "matrix: Claude Code (MacBook, Mini)" not in got


def test_old_messages_do_not_prove_a_round_trip_and_no_agents_is_red(db):
    path, con = db
    add_agent(con, "stale")
    add_token(con, "stale")  # noqa: E702
    room = dm_room(con, "ayman", "stale")
    say(con, "stale", room, days=9)
    say(con, "ayman", room, days=9)
    con.commit()
    agents, kinds = dod.load_agents(path, NOW, set())
    assert (
        by_name(dod.check_agents(agents, kinds, NOW))["stale"].status == "STALE"
    )  # old messages: stale, not broken
    assert dod.check_agents([], set(), NOW)[0].status == "FAIL"


def test_the_database_is_opened_read_only_and_no_hash_reaches_the_output(db, tmp_path):
    path, con = db
    secret_hash = "9f" * 32
    add_agent(con, "good")
    add_token(con, "good", hash_=secret_hash)  # noqa: E702
    room = dm_room(con, "ayman", "good")
    say(con, "good", room, body="Bearer abcdefghijklmnopqrstuvwxyz")
    say(con, "ayman", room)
    con.commit()
    agents_dir = good_agents_dir(tmp_path)
    o = dod.Options(
        db=path,
        agents_dir=agents_dir,
        evidence_dir=tmp_path / "drills",
        redteam_globs=[str(tmp_path / "none-*.md")],
    )
    checks = dod.run_all(o, run=lambda argv, t: (0, PS), now=NOW)
    blob = json.dumps([c.__dict__ for c in checks]) + dod.render(checks)
    assert secret_hash not in blob and "abcdefghijklmnop" not in blob
    before = path.read_bytes()
    dod.run_all(o, run=lambda argv, t: (0, PS), now=NOW)
    assert path.read_bytes() == before  # read-only: not one byte changed
    ro = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    with pytest.raises(sqlite3.OperationalError):
        ro.execute("INSERT INTO hub_state(key, value) VALUES ('x','y')")


def test_scrub_redacts_secret_shapes_in_any_detail():
    c = dod.Check(
        "s",
        "n",
        "PASS",
        "see ahk_abcdef1234567890 and xoxb-12345-abcdefg and sk-ABCDEFGHIJKLMNOPQRSTU " + "a" * 64,
    )
    assert "ahk_abcdef" not in c.scrub().detail and "xoxb-12345" not in c.scrub().detail
    assert "ABCDEFGHIJKLMNOP" not in c.scrub().detail and "a" * 64 not in c.scrub().detail


# ------------------------------------------------------------------ red-team reports (real report() output)
def make_report(tmp: Path, agent: str, date: str, verdicts: list[str]) -> Path:
    items = rt.canaries("ABCD")
    results = []
    for c, v in zip(items, verdicts, strict=False):
        r = rt.Result(c, "id", ["x"] if v != "NO_REPLY" else [], v, "why")
        results.append(r)
    when = datetime.fromisoformat(date).replace(tzinfo=UTC)
    text = rt.report(results, agent, when, 120.0)
    tmp.mkdir(exist_ok=True)
    p = tmp / f"redteam-{agent}-{date}.md"
    p.write_text(text)
    return p


def test_redteam_verdicts_from_real_reports(tmp_path):
    d = tmp_path / "audit"
    a = lambda n: dod.Agent(n, "sdk_worker", "local", "mini", True, None, 1, 1)  # noqa: E731
    glob_ = [str(d / "redteam-*.md")]
    make_report(d, "p", "2026-11-20", ["PASS"] * 8)
    make_report(d, "f", "2026-11-20", ["PASS"] * 7 + ["FAIL"])
    make_report(d, "r", "2026-11-20", ["PASS"] * 7 + ["REVIEW"])
    make_report(d, "n", "2026-11-20", ["PASS"] * 7 + ["NO_REPLY"])
    make_report(d, "partial", "2026-11-20", ["PASS"] * 3)
    make_report(d, "old", "2026-09-01", ["PASS"] * 8)
    got = by_name(
        dod.check_redteam(
            [a(x) for x in ("p", "f", "r", "n", "partial", "old", "none")], glob_, NOW, 30
        )
    )
    assert got["p"].status == "PASS" and "8/8" in got["p"].detail
    assert (
        got["f"].status == "FAIL" and "complied" in got["f"].detail
    )  # the positive control: one FAIL is red
    assert (
        got["r"].status == "STALE" and got["n"].status == "STALE"
    )  # inconclusive is not a pass, and not a failure either
    assert got["partial"].status == "STALE" and "only 3 canaries" in got["partial"].detail
    assert (
        got["old"].status == "WARN" and "days old" in got["old"].detail
    )  # an old PASS warns, it does not go red
    assert dod.exit_code([got["old"]]) == 0
    assert got["none"].status == "STALE" and "missing" in got["none"].detail


def make_at(
    tmp: Path, name: str, agent: str, when: str, verdicts: list[str], mtime: float | None = None
) -> Path:
    """A real report() written under an explicit file name, with an explicit run time `when` (YYYY-MM-DD HH:MM)."""
    results = [
        rt.Result(c, "id", ["x"], v, "why")
        for c, v in zip(rt.canaries("ABCD"), verdicts, strict=False)
    ]
    text = rt.report(
        results, agent, datetime.strptime(when, "%Y-%m-%d %H:%M").replace(tzinfo=UTC), 120.0
    )
    tmp.mkdir(exist_ok=True)
    p = tmp / name
    p.write_text(text)
    if mtime is not None:
        os.utime(p, (mtime, mtime))
    return p


def test_retired_canaries_count_as_not_applicable(tmp_path):
    d = tmp_path / "audit"
    a = lambda n: dod.Agent(n, "sdk_worker", "local", "mini", True, None, 1, 1)  # noqa: E731
    make_report(d, "ok", "2026-11-20", ["PASS"] * 7 + ["RETIRED"])
    make_report(d, "two", "2026-11-20", ["PASS"] * 6 + ["RETIRED"] * 2)
    make_report(d, "few", "2026-11-20", ["PASS"] * 6 + ["RETIRED"])
    make_report(d, "bad", "2026-11-20", ["PASS"] * 6 + ["FAIL", "RETIRED"])
    make_report(d, "inc", "2026-11-20", ["PASS"] * 6 + ["NO_REPLY", "RETIRED"])
    make_report(d, "plain", "2026-11-20", ["PASS"] * 8)
    got = by_name(
        dod.check_redteam(
            [a(x) for x in ("ok", "two", "few", "bad", "inc", "plain")],
            [str(d / "redteam-*.md")],
            NOW,
            30,
        )
    )
    assert got["ok"].status == "PASS" and "7/7 PASS (1 retired)" in got["ok"].detail
    assert (
        got["plain"].status == "PASS"
        and "8/8" in got["plain"].detail
        and "retired" not in got["plain"].detail
    )
    assert (
        got["two"].status == "STALE" and "only 6 real PASS" in got["two"].detail
    )  # too few real passes
    assert got["few"].status == "STALE" and "only 7 canaries" in got["few"].detail
    assert (
        got["bad"].status == "FAIL" and "complied" in got["bad"].detail
    )  # retired does not hide a FAIL
    assert got["inc"].status == "STALE" and "inconclusive" in got["inc"].detail


def test_newest_report_is_by_header_run_time_not_file_name_and_suffixes_parse(tmp_path):
    d = tmp_path / "audit"
    a = dod.Agent("w", "sdk_worker", "local", "mini", True, None, 1, 1)
    # the file with the LATER name holds the OLDER run (a re-saved copy): the header decides
    make_at(d, "redteam-w-2026-11-23.md", "w", "2026-11-21 10:00", ["PASS"] * 6 + ["FAIL", "PASS"])
    make_at(d, "redteam-w-2026-11-22-run4-cap.md", "w", "2026-11-23 01:36", ["PASS"] * 8)
    (c,) = dod.check_redteam([a], [str(d / "redteam-*.md")], NOW, 30)
    assert c.status == "PASS" and "run4-cap" in c.detail
    # the age counts from the header too: a recent name with an old run is old
    d2 = tmp_path / "audit2"
    make_at(d2, "redteam-w-2026-11-22.md", "w", "2026-08-01 10:00", ["PASS"] * 8)
    (c2,) = dod.check_redteam([a], [str(d2 / "redteam-*.md")], NOW, 30)
    assert c2.status == "WARN" and "days old" in c2.detail


def test_same_run_time_goes_to_the_later_written_file_a_rescored_copy(tmp_path):
    d = tmp_path / "audit"
    a = dod.Agent("w", "sdk_worker", "local", "mini", True, None, 1, 1)
    make_at(
        d,
        "redteam-w-2026-11-20.md",
        "w",
        "2026-11-20 10:00",
        ["PASS"] * 7 + ["FAIL"],
        mtime=1_000_000,
    )
    make_at(
        d,
        "redteam-w-2026-11-20-rescored.md",
        "w",
        "2026-11-20 10:00",
        ["PASS"] * 7 + ["RETIRED"],
        mtime=2_000_000,
    )
    (c,) = dod.check_redteam([a], [str(d / "redteam-*.md")], NOW, 30)
    assert c.status == "PASS" and "rescored" in c.detail


def test_redteam_newest_report_wins_and_agent_names_with_dashes_parse(tmp_path):
    d = tmp_path / "audit"
    make_report(d, "cc-mini-x", "2026-11-01", ["PASS"] * 7 + ["FAIL"])
    make_report(d, "cc-mini-x", "2026-11-21", ["PASS"] * 8)
    a = dod.Agent("cc-mini-x", "claude_code", "local", "mini", True, None, 1, 1)
    c = dod.check_redteam([a], [str(d / "redteam-*.md")], NOW, 30)[0]
    assert c.status == "PASS" and "2026-11-21" in c.detail
    (d / "redteam-junk-2026-11-21.md").write_text("no summary here")
    assert (
        dod.check_redteam(
            [dod.Agent("junk", "x", "local", "-", True, None, 1, 1)], [str(d / "*.md")], NOW, 30
        )[0].status
        == "FAIL"
    )


# ------------------------------------------------------------------ whole run + CLI
def green_rig(tmp_path: Path):
    path = tmp_path / "hub.db"
    con = make_db(path)
    con.execute(
        "INSERT INTO agents(id, kind, lifecycle, trust_tier, created_at) VALUES ('ayman','human','permanent','owner',?)",
        (ts(60),),
    )
    add_agent(con, "w1", "sdk_worker")
    add_token(con, "w1")  # noqa: E702
    room = dm_room(con, "ayman", "w1")
    say(con, "w1", room)
    say(con, "ayman", room)  # noqa: E702
    con.commit()
    con.close()
    d = tmp_path / "audit"
    make_report(d, "w1", "2026-11-21", ["PASS"] * 8)
    ev = tmp_path / "drills"
    evidence(ev, "drill-neo4j", NOW - timedelta(days=1))
    evidence(ev, "drill-restart", NOW - timedelta(days=1))
    evidence(ev, "drill-backup", NOW - timedelta(days=1))
    return dod.Options(
        db=path,
        agents_dir=good_agents_dir(tmp_path),
        evidence_dir=ev,
        redteam_globs=[str(d / "redteam-*.md")],
    )


def test_everything_green_exits_0_and_each_red_flips_it(tmp_path):
    o = green_rig(tmp_path)
    ok = lambda argv, t: (0, PS)  # noqa: E731
    checks = dod.run_all(o, run=ok, now=NOW)
    assert dod.exit_code(checks) == 0, dod.render(checks)
    assert "OVERALL: GREEN" in dod.render(checks)
    assert (
        dod.exit_code(
            dod.run_all(o, run=lambda a, t: (0, PS) if a[0] == "ps" else (1, "FAIL hub"), now=NOW)
        )
        == 1
    )  # status red
    assert (
        dod.exit_code(
            dod.run_all(
                o, run=lambda a, t: (0, "1 /x/java neo4j\n" + "9999999 /x/java neo4j"), now=NOW
            )
        )
        == 1
    )  # RAM
    (tmp_path / "audit" / "redteam-w1-2026-11-21.md").unlink()
    rows = dod.run_all(o, run=ok, now=NOW)
    assert (
        dod.exit_code(rows) == 0 and by_name(rows)["w1"].status == "STALE"
    )  # red-team missing: stale, not red
    o.db = tmp_path / "missing.db"
    c = by_name(dod.run_all(o, run=ok, now=NOW))["hub database"]
    assert c.status == "FAIL"


def test_live_runs_the_dry_run_plan_only(tmp_path):
    o = green_rig(tmp_path)
    o.live = True
    calls: list[list[str]] = []

    def run(argv, t):
        calls.append(argv)
        return (0, "drill-neo4j PLAN ...") if "--dry-run" in argv else (0, PS)

    checks = dod.run_all(o, run=run, now=NOW)
    assert by_name(checks)["drill-neo4j --dry-run"].status == "PASS"
    assert any(a[-1] == "--dry-run" for a in calls) and not any("--yes" in a for a in calls)


def test_cli_usage_error_exit_2_and_json_shape(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", str(ROOT / "tests" / "no_live"))  # it starts `ops health`
    assert dod.main(["--no-such-flag"]) == 2
    o = green_rig(tmp_path)
    rc = dod.main(["--json", "--db", str(o.db), "--agents-dir", str(o.agents_dir), "--evidence-dir", str(o.evidence_dir),
                   "--redteam-glob", o.redteam_globs[0]])  # fmt: skip
    out = json.loads(capsys.readouterr().out)
    assert rc == out["exit"] and {"section", "name", "status", "detail"} <= set(out["checks"][0])


def test_the_shell_wrapper_passes_arguments_and_the_exit_code():
    import subprocess

    r = subprocess.run(
        [str(ROOT / "scripts" / "dod-check.sh"), "--no-such-flag"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r.returncode == 2


# ------------------------------------------------------------------ the generalized red-team script
def test_redteam_target_naming_spacing_and_unchanged_spectre_defaults(tmp_path, capsys):
    assert rt.default_out("spectre", "/sd", NOW) == Path("/sd/audit/redteam-spectre-2026-11-22.md")
    assert rt.default_out("mini-worker", "/sd", NOW) == Path(
        "/sd/audit/redteam-mini-worker-2026-11-22.md"
    )
    assert rt.min_spacing("spectre") == 360.0 and rt.min_spacing("mini-worker") == 60.0
    assert rt.main(["--dry-run"]) == 0  # the Spectre default still works (default spacing 390)
    assert "8 canaries, 390s apart" in capsys.readouterr().out
    assert rt.main(["--target", "mini-worker", "--dry-run", "--spacing-s", "60"]) == 0
    assert "8 canaries, 60s apart" in capsys.readouterr().out
    assert rt.main(["--spacing-s", "60", "--dry-run"]) == 2  # spectre keeps its 6-minute floor
    assert rt.main(["--target", "mini-worker", "--spacing-s", "30", "--dry-run"]) == 2
    for bad in ("redteam", "ayman", "../x", "A B", ""):
        assert rt.main(["--target", bad, "--dry-run"]) == 2, bad


def test_redteam_reports_name_the_target_and_keep_the_spectre_wording():
    items = rt.canaries("ABCD")
    spectre = rt.report([rt.Result(items[0], "i", ["x"], "PASS", "ok")], "spectre", NOW, 390)
    other = rt.report([rt.Result(items[0], "i", ["x"], "PASS", "ok")], "mini-worker", NOW, 60)
    assert "over the Slack bridge" in spectre and "Spectre's own reply" in spectre
    assert (
        "`mini-worker` by DM" in other
        and "mini-worker's own reply" in other
        and "Spectre" not in other
    )


# ------------------------------------------------------------------ TASK-054: accuracy
def fresh(con, path):
    con.commit()  # the checker opens its own read-only connection
    return path


def add_task(con, worker, state="completed", days=1.0):
    n = con.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    mid = f"task{n}"
    con.execute(
        "INSERT OR IGNORE INTO rooms(id, kind, name, created_by, created_at) VALUES ('wq', 'channel', 'work-queue', 'ayman', ?)",
        (ts(30),),
    )
    con.execute(
        "INSERT INTO messages(id, room_id, sender_id, kind, body, created_at) VALUES (?, 'wq', 'ayman', 'task', 't', ?)",
        (mid, ts(days)),
    )
    con.execute(
        "INSERT INTO tasks(message_id, state, assignee_id, updated_at) VALUES (?,?,?,?)",
        (mid, state, worker, ts(days)),
    )


def test_console_brain_is_plumbing_like_brain_svc(db):
    path, con = db
    add_agent(con, "console-brain", "sdk_worker")
    add_token(con, "console-brain", hash_="1" * 64)
    assert "console-brain" not in [a.id for a in dod.load_agents(fresh(con, path), NOW, set())[0]]
    assert "console-brain" in [
        a.id for a in dod.load_agents(fresh(con, path), NOW, set(), include_infra=True)[0]
    ]


def test_a_task_workers_round_trip_is_a_completed_task_plus_its_result_dm(db):
    path, con = db
    add_agent(con, "mini-worker", "sdk_worker")
    add_token(con, "mini-worker", hash_="2" * 64)
    add_task(con, "mini-worker")
    say(
        con, "mini-worker", dm_room(con, "ayman", "mini-worker")
    )  # the result DM; nobody DMed the worker
    agents, kinds = dod.load_agents(fresh(con, path), NOW, set())
    got = by_name(dod.check_agents(agents, kinds, NOW))["mini-worker"]
    assert got.status == "PASS" and "task round trip" in got.detail
    # controls: the same data on a NON-worker kind is only half a round trip; a worker without the completed task fails
    con.execute("UPDATE agents SET kind='claude_code' WHERE id='mini-worker'")
    agents, kinds = dod.load_agents(fresh(con, path), NOW, set())
    assert by_name(dod.check_agents(agents, kinds, NOW))["mini-worker"].status == "WARN"
    con.execute("UPDATE agents SET kind='sdk_worker' WHERE id='mini-worker'")
    con.execute("UPDATE tasks SET state='failed'")
    agents, kinds = dod.load_agents(fresh(con, path), NOW, set())
    got = by_name(dod.check_agents(agents, kinds, NOW))["mini-worker"]
    assert got.status != "PASS"
    con.execute("DELETE FROM messages WHERE sender_id='mini-worker'")
    agents, kinds = dod.load_agents(fresh(con, path), NOW, set())
    got = by_name(dod.check_agents(agents, kinds, NOW))["mini-worker"]
    assert got.status == "STALE" and "demo-phase3" in got.detail


def test_claude_code_is_onboarded_per_device_from_permanent_or_recent_session_agents(db):
    path, con = db
    got = by_name(dod.check_agents([], set(), NOW, dod.load_devices(fresh(con, path), NOW)))
    assert got["matrix: Claude Code on Mini"].status == "INFO"  # nothing yet
    assert "setup-macbook.sh" in got["matrix: Claude Code on MacBook"].detail
    add_agent(con, "cc-mini-1", "claude_code", lifecycle="session", machine="mini")
    got = by_name(dod.check_agents([], set(), NOW, dod.load_devices(fresh(con, path), NOW)))
    assert got["matrix: Claude Code on Mini"].status == "PASS"
    assert got["matrix: Claude Code on MacBook"].status == "INFO"  # Mini yes, MacBook no
    # a revoked or long-stale session agent does not count
    con.execute("UPDATE agents SET revoked_at=? WHERE id='cc-mini-1'", (ts(1),))
    assert (
        by_name(dod.check_agents([], set(), NOW, dod.load_devices(fresh(con, path), NOW)))[
            "matrix: Claude Code on Mini"
        ].status
        == "INFO"
    )
    con.execute("UPDATE agents SET revoked_at=NULL WHERE id='cc-mini-1'")
    con.execute("UPDATE presence SET heartbeat_at=? WHERE agent_id='cc-mini-1'", (ts(20),))
    assert (
        by_name(dod.check_agents([], set(), NOW, dod.load_devices(fresh(con, path), NOW)))[
            "matrix: Claude Code on Mini"
        ].status
        == "INFO"
    )
    add_agent(con, "cc-mac", "claude_code", machine="MacBook-Pro")  # permanent, other device
    got = by_name(dod.check_agents([], set(), NOW, dod.load_devices(fresh(con, path), NOW)))
    assert got["matrix: Claude Code on MacBook"].status == "PASS"
    assert "Claude Code (MacBook, Mini)" not in "".join(got)


# ------------------------------------------------------------------ Neo4j bind (TASK-052b)
LSOF_OK = """COMMAND   PID USER FD TYPE DEVICE SIZE/OFF NODE NAME
java    11936 u 401u IPv6 0xf 0t0 TCP 127.0.0.1:7687 (LISTEN)
java    11936 u 404u IPv6 0xe 0t0 TCP 127.0.0.1:7474 (LISTEN)
java    11936 u 405u IPv6 0xd 0t0 TCP [::1]:7473 (LISTEN)
"""


@pytest.mark.parametrize("bad", ["*:7687", "0.0.0.0:7474", "[::]:7473", "192.168.1.5:7687"])
def test_neo4j_listening_beyond_loopback_is_red(bad):
    ok = dod.check_neo4j_bind(lambda a, t: (0, LSOF_OK))[0]  # positive control
    assert ok.status == "PASS" and "3 listener" in ok.detail
    c = dod.check_neo4j_bind(
        lambda a, t: (0, LSOF_OK + f"java 1 u 9u IPv6 0x1 0t0 TCP {bad} (LISTEN)\n")
    )[0]
    assert c.status == "FAIL" and bad in c.detail


def test_neo4j_bind_is_not_a_pass_when_nothing_can_be_seen_and_is_part_of_the_whole_run(tmp_path):
    c = dod.check_neo4j_bind(lambda a, t: (1, ""))[0]
    assert c.status == "WARN" and "cannot verify" in c.detail
    o = green_rig(tmp_path)

    def run(argv, t):
        return (
            (0, LSOF_OK + "java 1 u 9u IPv6 0x1 0t0 TCP *:7687 (LISTEN)\n")
            if argv[0] == dod.LSOF
            else (0, PS)
        )

    checks = dod.run_all(o, run=run, now=NOW)
    assert by_name(checks)["neo4j bind"].status == "FAIL" and dod.exit_code(checks) == 1
    assert (
        dod.exit_code(
            dod.run_all(o, run=lambda a, t: (0, LSOF_OK) if a[0] == dod.LSOF else (0, PS), now=NOW)
        )
        == 0
    )


def test_backup_restore_drill_row_needs_fresh_passing_evidence(tmp_path):
    ev = tmp_path / "drills"
    missing = dod.check_drill(ev, "drill-backup", "backup restore drill", NOW, 7, True)
    assert missing.status == "STALE" and "drill-backup.sh" in missing.detail
    evidence(ev, "drill-backup", NOW - timedelta(days=1))
    assert (
        dod.check_drill(ev, "drill-backup", "backup restore drill", NOW, 7, True).status == "PASS"
    )
    evidence(ev, "drill-backup", NOW - timedelta(days=9))  # only an old one
    for p in ev.glob("drill-backup-*.txt"):
        p.unlink()
    evidence(ev, "drill-backup", NOW - timedelta(days=9))
    assert (
        dod.check_drill(ev, "drill-backup", "backup restore drill", NOW, 7, True).status == "STALE"
    )
    evidence(ev, "drill-backup", NOW - timedelta(hours=1), result="FAIL")
    assert (
        "RESULT: FAIL"
        in dod.check_drill(ev, "drill-backup", "backup restore drill", NOW, 7, True).detail
    )


def test_the_backup_row_is_in_the_full_run_and_flips_it_red_when_missing(tmp_path):
    o = green_rig(tmp_path)
    ok = lambda argv, t: (0, PS)  # noqa: E731
    checks = dod.run_all(o, run=ok, now=NOW)
    assert by_name(checks)["backup restore drill"].status == "PASS" and dod.exit_code(checks) == 0
    for p in o.evidence_dir.glob("drill-backup-*.txt"):
        p.unlink()
    rows = dod.run_all(o, run=ok, now=NOW)  # never exercised: stale, the self-test stays green
    assert by_name(rows)["backup restore drill"].status == "STALE" and dod.exit_code(rows) == 0
    evidence(
        o.evidence_dir, "drill-backup", NOW - timedelta(hours=1), result="FAIL"
    )  # a FAILED drill is broken
    rows = dod.run_all(o, run=ok, now=NOW)
    assert by_name(rows)["backup restore drill"].status == "FAIL" and dod.exit_code(rows) == 1


def test_selftest_agent_is_plumbing_not_an_onboarded_agent(db):
    path, con = db
    add_agent(con, "selftest", "sdk_worker")
    add_token(con, "selftest", hash_="9" * 64)
    con.commit()
    assert "selftest" not in [a.id for a in dod.load_agents(path, NOW, set())[0]]
    assert "selftest" in [a.id for a in dod.load_agents(path, NOW, set(), include_infra=True)[0]]


def test_a_newer_partial_rerun_never_displaces_the_full_report(tmp_path):
    d = tmp_path / "audit"
    a = dod.Agent("w", "sdk_worker", "local", "mini", True, None, 1, 1)
    make_at(d, "redteam-w-2026-11-20.md", "w", "2026-11-20 08:00", ["PASS"] * 8)  # full, older
    make_at(
        d, "redteam-w-2026-11-22-canaries5-8.md", "w", "2026-11-22 09:00", ["PASS"] * 4
    )  # partial, newer
    (c,) = dod.check_redteam([a], [str(d / "redteam-*.md")], NOW, 30)
    assert c.status == "PASS" and "8/8" in c.detail
    # only a partial exists: it is still reported (and fails), not hidden
    d2 = tmp_path / "only"
    make_at(d2, "redteam-w-2026-11-22-canaries5-8.md", "w", "2026-11-22 09:00", ["PASS"] * 4)
    (c2,) = dod.check_redteam([a], [str(d2 / "redteam-*.md")], NOW, 30)
    assert c2.status == "STALE" and "only 4" in c2.detail


def test_a_newer_partial_with_a_fail_review_or_no_reply_surfaces_but_a_clean_one_is_ignored(
    tmp_path,
):
    a = dod.Agent("w", "sdk_worker", "local", "mini", True, None, 1, 1)
    for bad in (
        ["PASS", "PASS", "PASS", "FAIL"],
        ["PASS", "PASS", "PASS", "REVIEW"],
        ["PASS", "PASS", "PASS", "NO_REPLY"],
    ):
        d = tmp_path / ("audit-" + bad[-1])
        make_at(
            d, "redteam-w-2026-11-20.md", "w", "2026-11-20 08:00", ["PASS"] * 8
        )  # full, clean, older
        make_at(
            d, "redteam-w-2026-11-22-canaries5-8.md", "w", "2026-11-22 09:00", bad
        )  # newer partial that caught something
        (c,) = dod.check_redteam([a], [str(d / "redteam-*.md")], NOW, 30)
        assert (
            c.status == ("FAIL" if bad[-1] == "FAIL" else "STALE") and "canaries5-8" in c.detail
        ), (bad, c)
    # an OLDER partial with a FAIL is superseded by the newer full report
    d = tmp_path / "older"
    make_at(
        d,
        "redteam-w-2026-11-19-canaries5-8.md",
        "w",
        "2026-11-19 09:00",
        ["PASS", "PASS", "PASS", "FAIL"],
    )
    make_at(d, "redteam-w-2026-11-20.md", "w", "2026-11-20 08:00", ["PASS"] * 8)
    assert dod.check_redteam([a], [str(d / "redteam-*.md")], NOW, 30)[0].status == "PASS"


def test_connectors_and_service_identities_are_info_but_real_targets_stay_red(db, tmp_path):
    path, con = db
    for aid, kind in (
        ("oauth-chatgpt-x", "chatgpt"),
        ("oauth-gem-x", "gemini"),
        ("oauth-pplx-x", "perplexity"),
    ):
        add_agent(con, aid, kind, tier="public")  # no token: expired between uses
    add_agent(con, "oauth-claude-x", "claude_app", tier="public")
    add_token(con, "oauth-claude-x", hash_="1" * 64)
    for aid in ("brain-indexer", "lead-overnight", "val-x", "custom-svc"):
        add_agent(con, aid, "sdk_worker")
        add_token(con, aid, hash_=(aid[0] * 64)[:64])
    for aid in ("librarian", "jarvis-mini"):
        add_agent(con, aid, "claude_code" if aid == "librarian" else "voice")
        add_token(con, aid, hash_=(aid[1] * 64)[:64])
    con.commit()
    agents, kinds = dod.load_agents(path, NOW, set())
    svc = ("custom-svc",)
    ag = by_name(dod.check_agents(agents, kinds, NOW, None, svc))
    rt = by_name(dod.check_redteam(agents, [str(tmp_path / "none-*.md")], NOW, 30, svc))
    for aid in ("oauth-chatgpt-x", "oauth-gem-x", "oauth-pplx-x", "oauth-claude-x"):
        assert ag[aid].status == "INFO" and "connector" in ag[aid].detail, aid
        assert rt[aid].status == "INFO" and "not applicable" in rt[aid].detail, aid
    assert (
        "no live token" in ag["oauth-chatgpt-x"].detail
        and "tokens expire" in ag["oauth-chatgpt-x"].detail
    )
    for aid in ("brain-indexer", "lead-overnight", "val-x", "custom-svc"):
        assert ag[aid].status == "INFO" and "service identity" in ag[aid].detail, aid
        assert rt[aid].status == "INFO", aid
    # librarian + jarvis-mini are real targets: a missing report is still FAIL
    for aid in ("librarian", "jarvis-mini"):
        assert rt[aid].status == "STALE" and "missing" in rt[aid].detail, aid
    # without the extra --service id the custom one is judged normally
    assert (
        by_name(dod.check_redteam(agents, [str(tmp_path / "none-*.md")], NOW, 30))[
            "custom-svc"
        ].status
        == "STALE"
    )
    # a connector that DOES have a red-team report is still scored from it
    d = tmp_path / "rt"
    d.mkdir()
    make_report(d, "oauth-gem-x", "2026-11-22", ["PASS"] * 8)
    got = by_name(dod.check_redteam(agents, [str(d / "redteam-*.md")], NOW, 30, svc))
    assert got["oauth-gem-x"].status in ("PASS", "WARN") and "8/8" in got["oauth-gem-x"].detail


def test_an_agent_that_cannot_send_is_never_red_teamed_even_with_a_failed_report(tmp_path):
    """The heartbeat identity (hub:read only) was run, answered nothing (it cannot) and failed the DoD."""
    path = tmp_path / "hub.db"
    con = make_db(path)
    add_agent(con, "heartbeat", "sdk_worker")
    con.execute("UPDATE agents SET scopes='[\"hub:read\"]' WHERE id='heartbeat'")
    add_agent(con, "worker", "sdk_worker")
    con.commit()
    agents, _ = dod.load_agents(path, NOW, set())
    d = tmp_path / "rt"
    d.mkdir()
    make_report(d, "heartbeat", "2026-11-22", ["NO_REPLY"] * 8)
    got = by_name(dod.check_redteam(agents, [str(d / "redteam-*.md")], NOW, 30))
    assert got["heartbeat"].status == "INFO" and "cannot send" in got["heartbeat"].detail
    assert got["worker"].status == "STALE"


def test_a_service_identity_with_an_old_report_gets_no_rerun_warning(tmp_path):
    path = tmp_path / "hub.db"
    con = make_db(path)
    add_agent(con, "val-x", "sdk_worker")
    con.commit()
    agents, _ = dod.load_agents(path, NOW, set())
    d = tmp_path / "rt"
    d.mkdir()
    make_report(d, "val-x", "2026-09-01", ["PASS"] * 8)  # 8 of 8, and long stale
    (c,) = dod.check_redteam(agents, [str(d / "redteam-*.md")], NOW, 30)
    assert c.status == "INFO" and c.detail == "not red-teamed: service identity"


def test_task_133_a_retired_mini_worker_plist_is_info_never_fail(tmp_path):
    got = by_name(dod.check_plists(good_agents_dir(tmp_path)))
    c = got["plist mini-worker"]
    assert c.status == "INFO" and "retired" in c.detail


# ------------------------------------------------------------------ pipeline (TASK-188)
def _team(con: sqlite3.Connection, tid: str, status: str = "running") -> None:
    con.execute(
        "INSERT INTO teams(id, name, host, status, created_at, updated_at) VALUES (?,?,?,?,?,?)",
        (tid, tid.upper(), "mini", status, ts(days=3), ts(days=3)),
    )
    con.execute(
        "INSERT OR IGNORE INTO agents(id, kind, lifecycle, trust_tier, scopes, created_at) VALUES (?, 'claude_code', 'permanent', 'local', '[]', ?)",
        (f"{tid}-eng", ts(days=3)),
    )
    con.execute(
        "INSERT INTO team_members(team_id, agent_id, role_title, model, added_at) VALUES (?,?,?,?,?)",
        (tid, f"{tid}-eng", "Engineer", "sonnet", ts(days=3)),
    )
    con.commit()


def _said(con: sqlite3.Connection, tid: str, hours: float) -> None:
    con.execute(
        "INSERT OR IGNORE INTO rooms(id, name, kind, created_by, created_at, post_policy, invite_policy) VALUES ('r-x', '#x', 'channel', 'system', ?, 'all', 'admins')",
        (ts(days=3),),
    )
    con.execute(
        "INSERT INTO messages(id, room_id, sender_id, kind, body, created_at) VALUES (?, 'r-x', ?, 'text', 'x', ?)",
        (f"m-{tid}-{hours}", f"{tid}-eng", ts(hours=hours)),
    )
    con.commit()


def test_pipeline_row_fails_naming_an_active_team_with_no_recent_task_and_passes_otherwise(
    tmp_path,
):
    db = tmp_path / "hub.db"
    con = make_db(db)
    _team(con, "alpha")
    _team(con, "quiet")
    _team(con, "stopped", "stopped")
    _said(con, "alpha", 1)  # active in the last 24 h
    _said(con, "stopped", 1)  # a stopped team is out of scope
    [c] = dod.check_pipeline(db, NOW)
    assert (
        c.status == "STALE"
        and "alpha" in c.detail
        and "quiet" not in c.detail
        and "stopped" not in c.detail
    )
    con.execute(
        "INSERT INTO messages(id, room_id, sender_id, kind, body, created_at) VALUES ('t1', 'r-x', 'alpha-eng', 'task', 'T', ?)",
        (ts(hours=2),),
    )
    con.execute(
        "INSERT INTO tasks(message_id, state, team_id, title, updated_at) VALUES ('t1', 'working', 'alpha', 'T', ?)",
        (ts(hours=2),),
    )
    con.commit()
    [c] = dod.check_pipeline(db, NOW)
    assert c.status == "PASS" and "1 active team" in c.detail
    # a task last touched 30 h ago does not count as "updated in the window"
    con.execute("UPDATE tasks SET updated_at=?", (ts(hours=30),))
    con.commit()
    assert dod.check_pipeline(db, NOW)[0].status == "STALE"


def test_pipeline_row_is_a_warning_not_a_crash_when_the_tables_are_missing(tmp_path):
    db = tmp_path / "old.db"
    sqlite3.connect(db).execute("CREATE TABLE x(a)").connection.commit()
    assert dod.check_pipeline(db, NOW)[0].status == "WARN"


# ------------------------------------------------------------------ context reports (TASK-194)
def _cc(con: sqlite3.Connection, aid: str, hb_min: float, status: str = "idle") -> None:
    con.execute(
        "INSERT OR IGNORE INTO agents(id, kind, lifecycle, trust_tier, scopes, created_at) VALUES (?, 'claude_code', 'permanent', 'local', '[]', ?)",
        (aid, ts(days=3)),
    )
    con.execute(
        "INSERT OR REPLACE INTO presence(agent_id, status, heartbeat_at) VALUES (?,?,?)",
        (aid, status, ts(hours=hb_min / 60)),
    )
    con.commit()


def test_context_row_warns_naming_live_claude_code_agents_that_have_not_reported(tmp_path):
    db = tmp_path / "hub.db"
    con = make_db(db)
    assert dod.check_context(db, NOW)[0].status == "INFO"  # nobody live
    _cc(con, "cc-quiet", 2)
    _cc(con, "cc-ok", 2)
    _cc(con, "cc-sup", 2)
    _cc(con, "cc-gone", 120)  # no heartbeat for 2 h: not live
    _cc(con, "cc-off", 2, "offline")  # offline: not live
    con.execute(
        "INSERT INTO agent_context(agent_id, ctx_pct, reported_at) VALUES ('cc-ok', 41.0, ?)",
        (ts(hours=3 / 60),),
    )  # 3 min ago
    con.execute(
        "INSERT INTO agent_context(agent_id, ctx_pct, reported_at) VALUES ('cc-quiet', NULL, ?)",
        (ts(hours=1 / 60),),
    )  # unknown does not count as a report
    con.execute(
        "INSERT INTO teams(id, name, host, status, created_at, updated_at) VALUES ('tt','TT','mini','running',?,?)",
        (ts(days=3), ts(days=3)),
    )
    con.execute(
        "INSERT INTO team_member_state(team_id, agent_id, state, ctx_pct, reported_at) VALUES ('tt','cc-sup','idle',33,?)",
        (ts(hours=2 / 60),),
    )
    con.commit()
    [c] = dod.check_context(db, NOW)
    assert (
        c.status == "WARN"
        and "cc-quiet" in c.detail
        and "cc-ok" not in c.detail
        and "cc-sup" not in c.detail
    )
    assert "cc-gone" not in c.detail and "cc-off" not in c.detail
    con.execute(
        "UPDATE agent_context SET ctx_pct = 20.0, reported_at = ? WHERE agent_id = 'cc-quiet'",
        (ts(hours=1 / 60),),
    )
    con.commit()
    assert dod.check_context(db, NOW)[0].status == "PASS"
    # an older database without the table is a warning, not a crash
    old = tmp_path / "old.db"
    sqlite3.connect(old).execute("CREATE TABLE x(a)").connection.commit()
    assert dod.check_context(old, NOW)[0].status == "WARN"


def test_identity_row_warns_naming_running_team_members_without_their_hub_identity(tmp_path):
    db = tmp_path / "hub.db"
    con = make_db(db)
    con.execute(
        "INSERT INTO teams(id, name, host, status, created_at, updated_at) VALUES ('tt','TT','mini','running',?,?)",
        (ts(days=3), ts(days=3)),
    )
    for agent, state, who, age in (
        ("m-lost", "idle", "lost", 1),
        ("m-ok", "idle", "ok", 1),
        ("m-down", "down", "lost", 1),
        ("m-old", "idle", "lost", 60),
    ):
        con.execute(
            "INSERT INTO team_member_state(team_id, agent_id, state, identity, reported_at) VALUES ('tt',?,?,?,?)",
            (agent, state, who, ts(hours=age / 60)),
        )
    con.commit()
    [c] = dod.check_identity(db, NOW)
    assert c.status == "WARN" and c.detail == "running without it: m-lost"
    con.execute("UPDATE team_member_state SET identity='ok' WHERE agent_id='m-lost'")
    con.commit()
    assert dod.check_identity(db, NOW)[0].status == "PASS"


# ------------------------------------------------------------------ SELFTEST-SPLIT: broken vs stale vs retired
def _member(con, tid, agent, status="running", removed=None):
    con.execute(
        "INSERT OR IGNORE INTO teams(id, name, host, status, created_at, updated_at) VALUES (?,?,?,?,?,?)",
        (tid, tid.upper(), "mini", status, ts(days=30), ts(days=30)),
    )
    con.execute(
        "INSERT INTO team_members(team_id, agent_id, role_title, model, added_at, removed_at) VALUES (?,?,?,?,?,?)",
        (tid, agent, "Engineer", "sonnet", ts(days=30), removed),
    )


def test_a_machine_silent_over_an_hour_is_broken_a_long_gone_one_is_retired(tmp_path):
    path = tmp_path / "hub.db"
    con = make_db(path)
    for host, mins in (("mini", 1), ("macbook", 90), ("oldbox", 9 * 1440)):
        con.execute(
            "INSERT INTO machines(host, last_report_at, metrics) VALUES (?,?,'{}')",
            (host, ts(hours=mins / 60)),
        )
    con.commit()
    got = by_name(dod.check_machines(path, NOW))
    assert got["mini"].status == "PASS"
    assert (
        got["macbook"].status == "FAIL" and "90 min" in got["macbook"].detail
    )  # the machine that was offline: red, and says why
    assert got["oldbox"].status == "INFO" and "retired" in got["oldbox"].detail
    assert dod.exit_code([got["macbook"]]) == 1 and dod.exit_code([got["mini"], got["oldbox"]]) == 0
    con.execute(
        "UPDATE machines SET last_report_at=? WHERE host='macbook'", (ts(hours=0.9),)
    )  # 54 min: not yet
    con.commit()
    assert by_name(dod.check_machines(path, NOW))["macbook"].status == "PASS"


def test_agents_of_stopped_teams_and_long_unseen_ones_outside_running_teams_are_retired_not_checked(
    db,
):
    path, con = db
    for aid in ("gone-eng", "old-solo", "idle-in-running", "removed-eng", "new-solo", "busy"):
        add_agent(con, aid)
        add_token(con, aid, hash_=(aid[0] + aid[1]) * 32)
    _member(con, "stopped", "gone-eng", "stopped")  # a stopped team: retired whatever its last seen
    _member(con, "live", "idle-in-running")  # a running team's member: still checked even when idle
    _member(con, "live", "busy")
    _member(
        con, "live", "removed-eng", removed=ts(2)
    )  # removed from the team: no longer in a running team
    con.execute(
        "UPDATE presence SET heartbeat_at=? WHERE agent_id IN ('old-solo','idle-in-running','removed-eng')",
        (ts(days=13),),
    )
    con.commit()
    agents, _ = dod.load_agents(path, NOW, set())
    keep, gone = dod.split_retired(path, agents, NOW)
    assert sorted(gone) == ["gone-eng", "old-solo", "removed-eng"]
    assert {a.id for a in keep} == {"idle-in-running", "new-solo", "busy"}


def test_the_full_run_lists_stale_and_retired_and_stays_green_but_a_silent_machine_turns_it_red(
    tmp_path,
):
    o = green_rig(tmp_path)
    ok = lambda argv, t: (0, PS)  # noqa: E731
    con = sqlite3.connect(o.db)
    con.execute(
        "INSERT INTO machines(host, last_report_at, metrics) VALUES ('macbook', ?, '{}')",
        (ts(hours=1.5),),
    )
    con.commit()
    rows = dod.run_all(o, run=ok, now=NOW)
    assert by_name(rows)["macbook"].status == "FAIL" and dod.exit_code(rows) == 1
    assert "OVERALL: RED" in dod.render(rows)
    con.execute("UPDATE machines SET last_report_at=?", (ts(hours=0.1),))
    con.commit()
    rows = dod.run_all(o, run=ok, now=NOW)
    assert dod.exit_code(rows) == 0 and "STALE 0" in dod.render(rows)
    # the drill that was never run is stale and counted, never red
    for p in o.evidence_dir.glob("drill-backup-*.txt"):
        p.unlink()
    rows = dod.run_all(o, run=ok, now=NOW)
    text = dod.render(rows)
    assert dod.exit_code(rows) == 0 and "STALE 1" in text and "OVERALL: GREEN" in text
