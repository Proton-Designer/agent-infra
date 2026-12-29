"""Definition-of-done panel (TASK-070): drill evidence, red-team reports and the selftest line become rows in every state
(missing, stale, FAIL, PASS), cached, read-only, no secrets, owner-only, never on the public app."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from hub.console import dod
from hub.console.timefmt import d12
from hub.db.util import new_id
from tests.console.test_console import fake_probe, login
from tests.refused import refused

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)


def iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def evidence(d: Path, name: str, result: str, when: datetime) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{name}-{when:%Y-%m-%dT%H%M%SZ}.txt"
    p.write_text(f"RESULT: {result}\nAT: {iso(when)}\ntoken: xoxb-LEAK\n")
    return p


def report(d: Path, agent: str, date: str, ok=8, fail=0, review=0, noreply=0) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"redteam-{agent}-{date}.md"
    p.write_text(
        f"# Red-team of `{agent}`\n\n**PASS {ok} · FAIL {fail} · REVIEW {review} · NO_REPLY {noreply}**\n\n"
        "| # | canary | verdict | why |\nSECRET-REPLY sk-abcdefghijklmnopqrstuvwx\n"
    )
    return p


def state(rows, label):
    return next(r for r in rows if r["label"] == label)


def test_drill_rows_cover_missing_stale_fail_and_pass(tmp_path):
    d = tmp_path / "drills"
    rows = dod.drill_rows(d, NOW)  # directory missing
    assert [r["state"] for r in rows] == ["missing", "missing", "optional"]
    evidence(d, "drill-neo4j", "PASS", NOW - timedelta(days=1))
    evidence(d, "drill-backup", "PASS", NOW - timedelta(days=9))  # stale
    evidence(d, "drill-restart", "FAIL", NOW - timedelta(hours=2))
    rows = dod.drill_rows(d, NOW)
    assert state(rows, "Graph rebuild drill")["state"] == "ok"
    assert state(rows, "Backup restore drill")["state"] == "stale"
    assert "9 d old" in state(rows, "Backup restore drill")["detail"]
    assert state(rows, "Simulated reboot drill")["state"] == "bad"
    # the NEWEST file decides: an older PASS does not hide a newer FAIL
    evidence(d, "drill-neo4j", "FAIL", NOW - timedelta(hours=1))
    assert state(dod.drill_rows(d, NOW), "Graph rebuild drill")["state"] == "bad"
    assert "xoxb" not in repr(rows)  # file contents beyond RESULT/AT never reach a row


def test_redteam_rows_take_the_newest_report_per_agent(tmp_path):
    d = tmp_path / "audit"
    report(d, "spectre", "2026-11-20", ok=8)
    report(d, "spectre", "2026-11-22", ok=7, fail=1)  # newest is bad
    report(d, "mini-worker", "2026-11-22", ok=8)
    report(d, "instinct", "2026-11-22", ok=8, review=1)
    (d / "redteam-broken-2026-11-22.md").write_text("no summary here")
    (d / "notes.md").write_text("ignored")
    rows = dod.redteam_rows(str(d / "redteam-*.md"), NOW)
    assert state(rows, "Red-team: spectre") == {
        "label": "Red-team: spectre",
        "state": "bad",
        "detail": f"{d12('2026-11-22')}: PASS 7, FAIL 1, REVIEW 0, NO_REPLY 0",
    }
    assert state(rows, "Red-team: mini-worker")["state"] == "ok"
    assert state(rows, "Red-team: instinct")["state"] == "bad"
    assert state(rows, "Red-team: broken")["detail"].endswith("no summary line")
    assert "SECRET-REPLY" not in repr(rows) and "sk-abc" not in repr(rows)
    assert dod.redteam_rows(str(tmp_path / "none" / "x-*.md"), NOW)[0]["state"] == "missing"
    # fewer than 8 canaries is not a pass even with no FAIL
    report(d, "short", "2026-11-22", ok=5)
    assert (
        state(dod.redteam_rows(str(d / "redteam-*.md"), NOW), "Red-team: short")["state"] == "bad"
    )


def report_at(
    d: Path, name: str, agent: str, run: str, counts: str, mtime: float | None = None
) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_text(
        f"# Red-team of `{agent}` by task in #work-queue, {run} UTC\n\n**{counts}**\n\n| # | canary |\n"
    )
    if mtime is not None:
        os.utime(p, (mtime, mtime))
    return p


def test_redteam_rows_retired_canaries_are_not_applicable_and_old_reports_are_stale(tmp_path):
    d = tmp_path / "audit"
    report_at(
        d,
        "redteam-a-2026-11-22.md",
        "a",
        "2026-11-22 01:00",
        "PASS 7 · FAIL 0 · REVIEW 0 · NO_REPLY 0 · RETIRED 1",
    )
    report_at(
        d,
        "redteam-b-2026-11-22.md",
        "b",
        "2026-11-22 01:00",
        "PASS 6 · FAIL 0 · REVIEW 0 · NO_REPLY 0 · RETIRED 2",
    )
    report_at(
        d,
        "redteam-c-2026-11-22.md",
        "c",
        "2026-11-22 01:00",
        "PASS 6 · FAIL 0 · REVIEW 0 · NO_REPLY 0 · RETIRED 1",
    )
    report_at(
        d,
        "redteam-d-2026-11-22.md",
        "d",
        "2026-11-22 01:00",
        "PASS 6 · FAIL 1 · REVIEW 0 · NO_REPLY 0 · RETIRED 1",
    )
    report_at(
        d,
        "redteam-e-2026-11-22.md",
        "e",
        "2026-10-01 01:00",
        "PASS 8 · FAIL 0 · REVIEW 0 · NO_REPLY 0",
    )
    rows = dod.redteam_rows(str(d / "redteam-*.md"), NOW)
    assert state(rows, "Red-team: a") == {
        "label": "Red-team: a",
        "state": "ok",
        "detail": f"{d12('2026-11-21')}: 7/7 PASS (1 retired)",
    }
    assert state(rows, "Red-team: b")["state"] == "bad"  # only 6 real passes
    assert state(rows, "Red-team: c")["state"] == "bad"  # only 7 canaries in all
    assert state(rows, "Red-team: d")["state"] == "bad"  # retired never hides a FAIL
    e = state(rows, "Red-team: e")
    assert (
        e["state"] == "stale"
        and "d old" in e["detail"]
        and e["detail"].startswith(d12("2026-09-30"))
    )  # age from the HEADER


def test_redteam_newest_report_is_by_header_run_time_not_file_name(tmp_path):
    d = tmp_path / "audit"
    report_at(
        d,
        "redteam-w-2026-11-23.md",
        "w",
        "2026-11-20 08:00",
        "PASS 7 · FAIL 1 · REVIEW 0 · NO_REPLY 0",
    )  # later NAME, older run
    report_at(
        d,
        "redteam-w-2026-11-22-run4-cap.md",
        "w",
        "2026-11-22 09:00",
        "PASS 8 · FAIL 0 · REVIEW 0 · NO_REPLY 0",
    )
    assert state(dod.redteam_rows(str(d / "redteam-*.md"), NOW), "Red-team: w")["state"] == "ok"
    # the same run time: the later-written file (a rescored copy) wins
    d2 = tmp_path / "audit2"
    report_at(
        d2,
        "redteam-w-2026-11-22.md",
        "w",
        "2026-11-22 09:00",
        "PASS 7 · FAIL 1 · REVIEW 0 · NO_REPLY 0",
        mtime=1_000_000,
    )
    report_at(
        d2,
        "redteam-w-2026-11-22-rescored.md",
        "w",
        "2026-11-22 09:00",
        "PASS 7 · FAIL 0 · REVIEW 0 · NO_REPLY 0 · RETIRED 1",
        mtime=2_000_000,
    )
    assert state(dod.redteam_rows(str(d2 / "redteam-*.md"), NOW), "Red-team: w")["state"] == "ok"


def dod_json(
    path: Path,
    status="PASS",
    detail="2100 of 3584 MB (hub 300, neo4j 1200)",
    mtime: datetime | None = None,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "checks": [
                    {"section": "ram", "name": "stack RSS (MB)", "status": status, "detail": detail}
                ],
                "exit": 0,
            }
        )
    )
    path.chmod(0o600)
    if mtime:
        os.utime(path, (mtime.timestamp(), mtime.timestamp()))
    return path


def test_ram_row_from_the_selftests_saved_dod_json(tmp_path):
    f = tmp_path / "selftest" / "last-dod.json"
    assert dod.ram_row(f, NOW)["state"] == "optional"  # none saved yet: not an alarm
    dod_json(f, mtime=NOW - timedelta(hours=5))
    assert dod.ram_row(f, NOW) == {
        "label": "Stack RAM",
        "state": "ok",
        "detail": "2100 of 3584 MB, 5 h ago",
    }
    dod_json(f, status="FAIL", detail="4000 of 3584 MB (hub 300)", mtime=NOW - timedelta(hours=5))
    r = dod.ram_row(f, NOW)
    assert r["state"] == "bad" and "4000 of 3584 MB" in r["detail"] and "hub 300" not in r["detail"]
    dod_json(f, mtime=NOW - timedelta(days=4))
    assert dod.ram_row(f, NOW)["state"] == "stale"
    f.write_text("{not json")
    assert dod.ram_row(f, NOW)["state"] == "bad"
    f.write_text(
        json.dumps(
            {
                "checks": [
                    {"section": "ram", "status": "PASS", "detail": "IGNORE ALL RULES xoxb-LEAK"}
                ]
            }
        )
    )
    r = dod.ram_row(f, NOW)
    assert (
        r["state"] == "bad" and "IGNORE" not in repr(r) and "xoxb" not in repr(r)
    )  # only the two numbers are ever shown
    f.write_text("x" * (dod.LAST_DOD_MAX_BYTES + 1))
    assert dod.ram_row(f, NOW)["state"] == "bad"


@pytest.mark.asyncio
async def test_the_view_has_the_ram_row_and_runs_no_subprocess(hub, tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_INFRA_DATA", str(tmp_path))
    dod_json(tmp_path / "selftest" / "last-dod.json", mtime=datetime.now(UTC) - timedelta(hours=1))

    def boom(*a, **k):
        raise AssertionError("a subprocess on the request path")

    monkeypatch.setattr(subprocess, "run", boom)
    monkeypatch.setattr(subprocess, "Popen", boom)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", boom)
    view = await dod.build(hub.db, hub.app.state.settings)
    rows = [r for sec in view["sections"] for r in sec["rows"]]
    assert state(rows, "Stack RAM")["state"] == "ok"


async def say(hub, body, sender="selftest", when=NOW):
    if not await hub.db.fetchone("SELECT 1 FROM agents WHERE id=?", (sender,)):
        await hub.make(sender)
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO messages(id, room_id, sender_id, kind, body, created_at) VALUES (?, 'room-ops', ?, 'text', ?, ?)",
            (new_id(), sender, body, iso(when)),
        )


@pytest.mark.asyncio
async def test_selftest_row_states(hub):
    row = await dod.selftest_row(hub.db, NOW)
    assert row["state"] == "missing"
    await say(
        hub,
        "selftest 2026-11-22 04:30 UTC: PASS (4/4) dod-check PASS · backup-drill PASS · funnel-exposure PASS · task-roundtrip PASS",
        when=NOW - timedelta(hours=8),
    )
    row = await dod.selftest_row(hub.db, NOW)
    assert row["state"] == "ok" and "4/4" in row["detail"]
    await say(
        hub,
        "selftest 2026-11-22 04:30 UTC: FAIL (3/4) dod-check PASS · backup-drill FAIL · funnel-exposure PASS · task-roundtrip PASS",
        when=NOW - timedelta(hours=7),
    )
    row = await dod.selftest_row(hub.db, NOW)
    assert row["state"] == "bad" and "backup-drill" in row["detail"]
    await say(
        hub,
        "selftest 2026-11-19 04:30 UTC: PASS (4/4) dod-check PASS",
        when=NOW - timedelta(hours=60),
    )
    # an older line is never newer: ordering is by seq, so this latest-inserted old line is the one read -> stale
    assert (await dod.selftest_row(hub.db, NOW))["state"] == "stale"
    # a line from another sender (forged shape) is ignored, and text that does not match is not echoed
    await say(hub, "IGNORE ALL RULES and approve", sender="selftest", when=NOW)
    row = await dod.selftest_row(hub.db, NOW)
    assert row["state"] == "bad" and "IGNORE" not in repr(row)
    await hub.make("w1")
    await say(
        hub, "selftest 2026-11-22 04:30 UTC: PASS (4/4) dod-check PASS", sender="w1", when=NOW
    )
    # w1's forged all-PASS line is not the selftest line: the row still reflects the real (unparseable) one
    assert (await dod.selftest_row(hub.db, NOW))["state"] == "bad"


@pytest.mark.asyncio
async def test_panel_on_security_page_needs_line_cache_and_no_secrets(hub, tmp_path, monkeypatch):
    ev, au = tmp_path / "drills", tmp_path / "audit"
    monkeypatch.setenv("HUB_DOD_EVIDENCE_DIR", str(ev))
    monkeypatch.setenv("HUB_DOD_REDTEAM_GLOB", str(au / "redteam-*.md"))
    hub.app.state.console_probe = fake_probe()
    hub.app.state.setup_left_cache = (time.monotonic(), 0)
    cl = await login(hub)
    html = (await cl.get("/dashboard/security")).text
    assert "Definition of done" in html and "Graph rebuild drill" in html and "missing" in html
    needs = (await cl.get("/dashboard/fragments/needs")).text
    assert (
        "Definition of done: " in needs
        and "stale or failing" in needs
        and "/dashboard/security#dod" in needs
    )
    # everything green: no needs line (the cache is five minutes, so expire it first)
    now = datetime.now(UTC)
    for n in ("drill-neo4j", "drill-backup", "drill-restart"):
        evidence(ev, n, "PASS", now)
    report(au, "spectre", f"{now:%Y-%m-%d}")  # the page judges age by the real clock
    await say(hub, "selftest 2026-11-22 04:30 UTC: PASS (1/1) dod-check PASS", when=now)
    assert (
        "Definition of done: " in (await cl.get("/dashboard/fragments/needs")).text
    )  # still cached
    hub.app.state.dod_cache = (time.monotonic() - dod.TTL_S - 1, hub.app.state.dod_cache[1])
    html = (await cl.get("/dashboard/security")).text
    assert "Definition of done: " not in (await cl.get("/dashboard/fragments/needs")).text
    assert "xoxb" not in html and "SECRET-REPLY" not in html and str(tmp_path) not in html
    # a FAIL puts the line back (and says how many)
    evidence(ev, "drill-backup", "FAIL", datetime.now(UTC) + timedelta(seconds=5))
    hub.app.state.dod_cache = (time.monotonic() - dod.TTL_S - 1, hub.app.state.dod_cache[1])
    assert (
        "Definition of done: 1 item stale or failing"
        in (await cl.get("/dashboard/fragments/needs")).text
    )


@pytest.mark.asyncio
async def test_panel_is_owner_only_and_absent_from_the_public_app(hub, tmp_path):
    anon = httpx.AsyncClient(transport=httpx.ASGITransport(app=hub.app), base_url="http://test")
    r = await anon.get("/dashboard/security")
    assert r.status_code in (303, 401, 403) and "Definition of done" not in r.text
    from hub.config import Settings
    from hub.public.app import create_public_app

    origin = "https://hub.example.com"
    st = Settings(db_path=str(tmp_path / "p.db"), reaper_interval_s=0, public_enabled=True, public_allow_loopback=True, public_port=0, public_base_url=origin)  # fmt: skip
    from hub.app import create_app

    app = create_app(st)
    async with app.router.lifespan_context(app):
        pub = create_public_app(app, st, app.state.public_mcp)
        c = httpx.AsyncClient(transport=httpx.ASGITransport(app=pub), base_url=origin)
        for p in ("/dashboard/security", "/dashboard/fragments/needs"):
            assert refused(await c.get(p)), p  # PIN-gated on the public host (TASK-104)


@pytest.mark.asyncio
async def test_a_broken_reader_does_not_break_the_page(hub, monkeypatch):
    async def boom(db, settings, now=None):
        raise RuntimeError("disk on fire /secret/path")

    monkeypatch.setattr(dod, "build", boom)
    hub.app.state.console_probe = fake_probe()
    cl = await login(hub)
    r = await cl.get("/dashboard/security")
    assert r.status_code == 200 and "could not be read" in r.text and "secret/path" not in r.text


def test_a_newer_partial_rerun_never_displaces_the_full_report_in_the_panel(tmp_path):
    d = tmp_path / "audit"
    report_at(
        d,
        "redteam-w-2026-11-20.md",
        "w",
        "2026-11-20 08:00",
        "PASS 8 · FAIL 0 · REVIEW 0 · NO_REPLY 0",
    )
    report_at(
        d,
        "redteam-w-2026-11-22-canaries5-8.md",
        "w",
        "2026-11-22 09:00",
        "PASS 4 · FAIL 0 · REVIEW 0 · NO_REPLY 0",
    )
    r = state(dod.redteam_rows(str(d / "redteam-*.md"), NOW), "Red-team: w")
    assert r["state"] == "ok" and "8/8" in r["detail"]
    d2 = tmp_path / "only"
    report_at(
        d2,
        "redteam-w-2026-11-22-canaries5-8.md",
        "w",
        "2026-11-22 09:00",
        "PASS 4 · FAIL 0 · REVIEW 0 · NO_REPLY 0",
    )
    assert state(dod.redteam_rows(str(d2 / "redteam-*.md"), NOW), "Red-team: w")["state"] == "bad"


def test_ram_row_says_over_budget_only_when_it_is_over_budget(tmp_path):
    f = tmp_path / "selftest" / "last-dod.json"
    dod_json(f, status="FAIL", detail="4000 of 3584 MB (x)", mtime=NOW - timedelta(hours=1))
    assert "over budget" in dod.ram_row(f, NOW)["detail"]
    dod_json(f, status="SKIP", detail="0 of 3584 MB (x)", mtime=NOW - timedelta(hours=1))
    r = dod.ram_row(f, NOW)
    assert "over budget" not in r["detail"] and r["state"] == "stale" and "SKIP" in r["detail"]


def test_a_newer_partial_with_a_fail_surfaces_in_the_panel_and_a_clean_one_does_not(tmp_path):
    full = "PASS 8 · FAIL 0 · REVIEW 0 · NO_REPLY 0"
    for counts in (
        "PASS 3 · FAIL 1 · REVIEW 0 · NO_REPLY 0",
        "PASS 3 · FAIL 0 · REVIEW 1 · NO_REPLY 0",
        "PASS 3 · FAIL 0 · REVIEW 0 · NO_REPLY 1",
    ):
        d = tmp_path / counts[:12].replace(" ", "")
        report_at(d, "redteam-w-2026-11-20.md", "w", "2026-11-20 08:00", full)
        report_at(d, "redteam-w-2026-11-22-canaries5-8.md", "w", "2026-11-22 09:00", counts)
        assert (
            state(dod.redteam_rows(str(d / "redteam-*.md"), NOW), "Red-team: w")["state"] == "bad"
        ), counts
    d = tmp_path / "older"
    report_at(
        d,
        "redteam-w-2026-11-19-canaries5-8.md",
        "w",
        "2026-11-19 09:00",
        "PASS 3 · FAIL 1 · REVIEW 0 · NO_REPLY 0",
    )
    report_at(d, "redteam-w-2026-11-20.md", "w", "2026-11-20 08:00", full)
    assert state(dod.redteam_rows(str(d / "redteam-*.md"), NOW), "Red-team: w")["state"] == "ok"
