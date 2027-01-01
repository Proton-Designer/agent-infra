"""scripts/drill-neo4j.sh, scripts/drill-restart.sh and scripts/drill_lib.py against fakes (never a real launchctl,
Neo4j or Mac service). The drills themselves are run live by the lead."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
FAKE = Path(__file__).with_name("fake_drill_tools.py")
LIB = SCRIPTS / "drill_lib.py"
NOTES = {"notes": 120, "links": 340, "embedded": 120, "suggested": 7}
EMPTY = {"notes": 0, "links": 0, "embedded": 0, "suggested": 0}
ALL = [
    "com.agent-infra.tailscaled", "com.agent-infra.neo4j", "sh.brew.ollama", "com.agent-infra.hub",
    "com.agent-infra.brain-mcp", "com.agent-infra.brain-indexer", "com.agent-infra.hub-node",
    "com.agent-infra.backup",
]  # fmt: skip
INDEXER = "com.agent-infra.brain-indexer"


def lib(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(LIB), *args], input=stdin, capture_output=True, text=True, timeout=30
    )


def counts_files(tmp_path: Path, before: dict, after: dict) -> tuple[str, str]:
    b, a = tmp_path / "b.json", tmp_path / "a.json"
    b.write_text(json.dumps(before))
    a.write_text(json.dumps(after))
    return str(b), str(a)


# ------------------------------------------------------------------ drill_lib (the compare logic)
def test_compare_passes_when_everything_came_back(tmp_path):
    r = lib("compare", *counts_files(tmp_path, NOTES, NOTES))
    assert r.returncode == 0 and "OVERALL: PASS" in r.stdout


@pytest.mark.parametrize("field", ["notes", "links", "embedded"])
def test_compare_fails_on_any_lost_rows(tmp_path, field):
    after = {**NOTES, field: NOTES[field] - 1}
    r = lib("compare", *counts_files(tmp_path, NOTES, after))
    assert r.returncode == 1 and field in r.stdout and "FAIL" in r.stdout


def test_compare_tolerance_and_extra_rows(tmp_path):
    shrunk = {**NOTES, "notes": 119}
    assert (
        lib("compare", *counts_files(tmp_path, NOTES, shrunk)).returncode == 1
    )  # exact by default
    assert (
        lib("compare", "--tolerance-pct", "1", *counts_files(tmp_path, NOTES, shrunk)).returncode
        == 0
    )
    grown = {
        **NOTES,
        "notes": 130,
        "links": 400,
    }  # notes added to Drive meanwhile: nothing was lost
    assert lib("compare", *counts_files(tmp_path, NOTES, grown)).returncode == 0
    assert (
        lib("compare", "--tolerance-pct", "-1", *counts_files(tmp_path, NOTES, NOTES)).returncode
        == 2
    )


def test_compare_suggested_is_informational_and_no_embeddings_is_skipped(tmp_path):
    assert lib("compare", *counts_files(tmp_path, NOTES, {**NOTES, "suggested": 0})).returncode == 0
    plain = {"notes": 5, "links": 1, "embedded": 0, "suggested": 0}
    r = lib("compare", *counts_files(tmp_path, plain, plain))
    assert r.returncode == 0 and "no embeddings" in r.stdout


def test_compare_refuses_an_empty_before_and_garbage(tmp_path):
    assert lib("compare", *counts_files(tmp_path, EMPTY, EMPTY)).returncode == 1
    bad = tmp_path / "bad.json"
    bad.write_text('{"notes": "many"}')
    ok = tmp_path / "ok.json"
    ok.write_text(json.dumps(NOTES))
    assert lib("compare", str(ok), str(bad)).returncode == 1
    assert lib("compare", str(ok), str(tmp_path / "missing.json")).returncode == 1


def test_table_needs_rows_and_any_fail_fails():
    assert lib("table", stdin="").returncode == 1  # a drill that checked nothing did not pass
    assert lib("table", stdin="a\tPASS\tok\nb\tSKIP\t-\n").returncode == 0
    r = lib("table", stdin="a\tPASS\tok\nb\tFAIL\tboom\n")
    assert r.returncode == 1 and "boom" in r.stdout and "OVERALL: FAIL" in r.stdout


# ------------------------------------------------------------------ the rig for the shell drills
class Rig:
    def __init__(self, tmp: Path, labels: list[str] = ALL) -> None:
        self.d = tmp / "state"
        (self.d / "loaded").mkdir(parents=True)
        self.agents = tmp / "agents"
        self.agents.mkdir()
        self.bin = tmp / "bin"
        self.bin.mkdir()
        for role in ("launchctl", "kill", "prod", "brew", "tsx", "nc", "curl"):
            w = self.bin / role
            w.write_text(f'#!/bin/sh\nFAKE_ROLE={role} exec "{sys.executable}" "{FAKE}" "$@"\n')
            w.chmod(w.stat().st_mode | stat.S_IXUSR)
        for i, label in enumerate(labels):
            keep = "" if label.endswith("backup") else "<key>KeepAlive</key><true/>"
            (self.agents / f"{label}.plist").write_text(
                f"<plist><dict><key>Label</key>{keep}</dict></plist>"
            )
            pid = (
                str(90000000 + i) if label.endswith("brain-indexer") else str(500 + i)
            )  # never a real pid
            (self.d / "loaded" / label).write_text("" if label.endswith("backup") else pid)
            if label.endswith("brain-indexer"):
                (self.d / "indexer_up").touch()
        (self.d / "counts.json").write_text(json.dumps(NOTES))
        (self.d / "rebuild.json").write_text(json.dumps(NOTES))

    def wrapper(self, name: str, body: str) -> str:
        p = self.bin / name
        p.write_text("#!/bin/sh\n" + body)
        p.chmod(0o755)
        return str(p)

    def env(self, **kw: str) -> dict[str, str]:
        e = {
            "PATH": os.environ["PATH"], "HOME": str(self.d), "FAKE_DRILL": str(self.d),
            "LAUNCHCTL": str(self.bin / "launchctl"), "KILL_BIN": str(self.bin / "kill"),
            "PROD_SH": str(self.bin / "prod"), "TS_EXPOSE": str(self.bin / "tsx"),
            "BREW": str(self.bin / "brew"), "AGENTS_DIR": str(self.agents),
            "NC": str(self.bin / "nc"), "CURL": str(self.bin / "curl"),
            "DRILL_EVIDENCE_DIR": str(self.d.parent / "evidence"),
            "POLL_S": "0.1", "STATUS_WAIT_S": "1", "KILL_WAIT_S": "1", "NEO4J_WAIT_S": "1",
        }  # fmt: skip
        e.update(kw)
        return e

    def run(self, script: str, *args: str, **kw: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(SCRIPTS / script), *args],
            env=self.env(**kw), capture_output=True, text=True, timeout=60,
        )  # fmt: skip

    def log(self) -> list[str]:
        p = self.d / "log"
        return p.read_text().splitlines() if p.exists() else []

    def loaded(self) -> set[str]:
        return {p.name for p in (self.d / "loaded").iterdir()}


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


# ------------------------------------------------------------------ drill-restart.sh
def test_restart_refuses_without_yes_and_dry_run_changes_nothing(rig):
    assert rig.run("drill-restart.sh").returncode == 2
    r = rig.run("drill-restart.sh", "--dry-run")
    assert r.returncode == 0 and "com.agent-infra.hub" in r.stdout and "kill -9 test" in r.stdout
    assert "no KeepAlive" in r.stdout  # backup
    assert not any(ln.startswith(("launchctl boot", "kill")) for ln in rig.log())


def test_restart_passes_and_bootstraps_in_install_order(rig):
    r = rig.run("drill-restart.sh", "--yes")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "OVERALL: PASS" in r.stdout
    boots = [
        ln.split("/")[-1].removesuffix(".plist")
        for ln in rig.log()
        if ln.startswith("launchctl bootstrap")
    ]
    assert boots[:4] == [
        "com.agent-infra.tailscaled",
        "com.agent-infra.neo4j",
        "sh.brew.ollama",
        "com.agent-infra.hub",
    ]
    assert boots[-1] == "com.agent-infra.backup"
    outs = [ln.split("/")[-1] for ln in rig.log() if ln.startswith("launchctl bootout")]
    assert (
        outs[0] == "com.agent-infra.backup" and outs[-1] == "com.agent-infra.tailscaled"
    )  # reverse
    assert rig.loaded() == set(ALL)  # everything is back
    assert (
        sum(1 for ln in rig.log() if ln.startswith("kill -9")) == len(ALL) - 1
    )  # backup: no KeepAlive
    assert "B:com.agent-infra.backup" in r.stdout and "SKIP" in r.stdout


def test_restart_fails_when_a_service_does_not_come_back_after_kill9(rig):
    (rig.d / "nokeep").write_text("com.agent-infra.hub")
    r = rig.run("drill-restart.sh", "--yes")
    assert r.returncode == 1 and "OVERALL: FAIL" in r.stdout
    assert "B:com.agent-infra.hub" in r.stdout and "did not bring it back" in r.stdout


def test_restart_fails_when_status_never_goes_ok_and_when_the_exposure_check_fails(rig):
    (rig.d / "prod_rc").write_text("1")
    r = rig.run("drill-restart.sh", "--yes")
    assert r.returncode == 1 and "A:prod.sh status" in r.stdout
    (rig.d / "prod_rc").write_text("0")
    (rig.d / "ts_rc").write_text("1")
    r = rig.run("drill-restart.sh", "--yes")
    assert r.returncode == 1 and "tailscale-expose check" in r.stdout
    assert any(
        "--require" in ln for ln in rig.log()
    )  # the funnel must be back up, not merely "nothing exposed"


def test_restart_waits_for_status_and_tolerates_slow_startup(rig):
    (rig.d / "prod_fail_first").write_text("3")
    r = rig.run("drill-restart.sh", "--yes", STATUS_WAIT_S="30")
    assert r.returncode == 0, r.stdout + r.stderr


def test_restart_skips_services_that_were_not_loaded(rig):
    (rig.d / "loaded" / "com.agent-infra.hub-node").unlink()
    r = rig.run("drill-restart.sh", "--yes")
    assert r.returncode == 0 and "not loaded before the drill" in r.stdout
    assert (
        "com.agent-infra.hub-node" not in rig.loaded()
    )  # a drill never starts what was not running


def test_restart_interrupted_run_puts_services_back(rig):
    marker = rig.d / "slow-started"
    slow = rig.wrapper(
        "slowlc",
        f'case "$*" in *bootstrap*ollama*) touch "{marker}"; sleep 1;; esac\n'
        f'exec "{rig.bin / "launchctl"}" "$@"\n',
    )  # the drill is terminated while it is still bringing services back up
    p = subprocess.Popen(
        ["bash", str(SCRIPTS / "drill-restart.sh"), "--yes"],
        env=rig.env(LAUNCHCTL=slow, POLL_S="0.05"),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )  # fmt: skip
    deadline = time.time() + 20
    while time.time() < deadline and not marker.exists():
        time.sleep(0.02)
    p.terminate()
    p.wait(timeout=30)
    assert rig.loaded() == set(ALL)
    boots = [
        ln.split("/")[-1].removesuffix(".plist")
        for ln in rig.log()
        if ln.startswith("launchctl bootstrap")
    ]
    # cut short at ollama; the EXIT trap restores the rest in INSTALL order (eng3 S1). The orphaned slow
    # wrapper may log one extra (refused) bootstrap of ollama, so compare the first occurrences.
    first = list(dict.fromkeys(boots))
    assert first == ALL


# ------------------------------------------------------------------ drill-neo4j.sh
def test_neo4j_refuses_without_yes_and_dry_run_prints_the_plan_without_touching_anything(rig):
    assert rig.run("drill-neo4j.sh").returncode == 2
    r = rig.run("drill-neo4j.sh", "--dry-run")
    assert (
        r.returncode == 0 and "brain wipe --yes" in r.stdout and "no files are deleted" in r.stdout
    )
    assert rig.log() == []


def test_neo4j_full_pass_in_the_right_order(rig):
    r = rig.run("drill-neo4j.sh", "--yes")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "drill-neo4j: PASS" in r.stdout
    seq = [
        ln.split()[0] + ":" + ln.split()[1]
        for ln in rig.log()
        if ln.startswith(
            (
                "brew",
                "launchctl kickstart",
                "launchctl boot",
                "prod brain wipe",
                "prod brain rebuild",
            )
        )
    ]
    assert seq == [
        "launchctl:kickstart", "launchctl:bootout", "prod:brain", "prod:brain", "launchctl:bootstrap"
    ]  # kickstart neo4j, stop indexer, wipe, rebuild, start indexer; never brew  # fmt: skip
    assert INDEXER in rig.loaded()
    assert json.loads((rig.d / "counts.json").read_text()) == NOTES


def test_neo4j_the_rebuild_runs_only_with_the_indexer_stopped(rig):
    # the fake prod refuses a rebuild while the indexer is loaded, like the real ops guard: a pass proves the order
    assert rig.run("drill-neo4j.sh", "--yes").returncode == 0


def test_neo4j_leaves_a_note_that_the_indexer_is_off_on_purpose_while_it_rebuilds(rig):
    notes = rig.d / "notes"
    notes.mkdir()
    seen = rig.d / "seen"
    prod = rig.wrapper(
        "prod-look",
        f'case "$*" in *rebuild*) cp "{notes}/com.agent-infra.brain-indexer.json" "{seen}" ;; esac\n'
        f'exec "{rig.bin / "prod"}" "$@"\n',
    )
    r = rig.run("drill-neo4j.sh", "--yes", PROD_SH=prod, AGENT_INFRA_OFF_DIR=str(notes))
    assert r.returncode == 0, r.stdout + r.stderr
    note = json.loads(seen.read_text())
    assert "rebuilt" in note["why"] and note["until"] > time.time() + 3600 and note["pid"]
    assert not list(notes.iterdir())  # it runs again: taken away


def test_neo4j_fails_when_the_rebuild_loses_notes_and_still_restarts_the_indexer(rig):
    (rig.d / "rebuild.json").write_text(json.dumps({**NOTES, "notes": 100}))
    r = rig.run("drill-neo4j.sh", "--yes", "--embed-wait-s", "0")
    assert r.returncode == 1 and "FAIL" in r.stdout
    assert INDEXER in rig.loaded()


def test_neo4j_tolerance_option_forgives_a_small_shrink(rig):
    (rig.d / "rebuild.json").write_text(json.dumps({**NOTES, "notes": 119}))
    assert rig.run("drill-neo4j.sh", "--yes", "--embed-wait-s", "0").returncode == 1
    r = rig.run("drill-neo4j.sh", "--yes", "--embed-wait-s", "0", "--tolerance-pct", "1")
    assert r.returncode == 0, r.stdout + r.stderr


def test_neo4j_fails_when_embeddings_do_not_come_back(rig):
    (rig.d / "rebuild.json").write_text(json.dumps({**NOTES, "embedded": 0}))
    r = rig.run("drill-neo4j.sh", "--yes", "--embed-wait-s", "0")
    assert r.returncode == 1 and "embedded" in r.stdout


def test_neo4j_aborts_on_an_empty_graph_before_touching_anything(rig):
    (rig.d / "counts.json").write_text(json.dumps(EMPTY))
    r = rig.run("drill-neo4j.sh", "--yes")
    assert r.returncode == 1 and not any("wipe" in ln or "bootout" in ln for ln in rig.log())


def test_neo4j_never_wipes_if_the_indexer_could_not_be_stopped(rig):
    bad = rig.wrapper(
        "badlc", f'[ "$1" = bootout ] && exit 1\nexec "{rig.bin / "launchctl"}" "$@"\n'
    )
    r = rig.run("drill-neo4j.sh", "--yes", LAUNCHCTL=bad)
    assert r.returncode == 1 and not any("wipe" in ln for ln in rig.log())
    assert json.loads((rig.d / "counts.json").read_text()) == NOTES


def test_neo4j_unreachable_graph_is_reported_as_such_not_as_a_wipe_problem(rig):
    dead = rig.wrapper("deadprod", f'[ "$2" = counts ] && exit 1\nexec "{rig.bin / "prod"}" "$@"\n')
    r = rig.run("drill-neo4j.sh", "--yes", PROD_SH=dead)
    assert r.returncode == 1 and "cannot read the graph counts" in r.stderr
    assert not any("wipe" in ln or "bootout" in ln for ln in rig.log())


def test_neo4j_a_failed_wipe_restarts_the_indexer(rig):
    bad = rig.wrapper("badprod", f'[ "$2" = wipe ] && exit 1\nexec "{rig.bin / "prod"}" "$@"\n')
    r = rig.run("drill-neo4j.sh", "--yes", PROD_SH=bad)
    assert r.returncode == 1 and INDEXER in rig.loaded()


def test_neo4j_a_wipe_that_does_not_empty_the_graph_is_a_failure(rig):
    noop = rig.wrapper("noopwipe", f'[ "$2" = wipe ] && exit 0\nexec "{rig.bin / "prod"}" "$@"\n')
    r = rig.run("drill-neo4j.sh", "--yes", PROD_SH=noop)
    assert r.returncode == 1 and "not empty" in r.stderr


# ------------------------------------------------------------------ TASK-039c: S3 (private forwards), S4 (preflight)
def checks_of(rig):
    return [ln for ln in rig.log() if ln.startswith("tsx check")]


def test_s3_the_drill_requires_the_private_forwards_that_were_up_before(rig):
    (rig.d / "ports_out").write_text("neo4j=on ssh=on vnc=off")
    r = rig.run("drill-restart.sh", "--yes")
    assert r.returncode == 0, r.stdout + r.stderr
    cs = checks_of(rig)
    assert cs and all(
        "--require-neo4j" in c and "--require-ssh" in c and "--require-vnc" not in c for c in cs
    )
    assert len(cs) >= 2  # after Phase A and after Phase B
    assert "private forwards before the drill: neo4j=on ssh=on vnc=off" in r.stdout


def test_s3_a_forward_lost_in_the_restart_is_a_fail(rig):
    (rig.d / "ports_out").write_text("neo4j=on ssh=on vnc=on")
    (rig.d / "ports_now").write_text("neo4j=on ssh=off vnc=on")  # ssh did not come back
    r = rig.run("drill-restart.sh", "--yes")
    assert r.returncode == 1 and "OVERALL: FAIL" in r.stdout
    assert "A:tailscale-expose check" in r.stdout and "--require-ssh" in r.stdout


def test_s3_without_private_forwards_only_the_funnel_is_required(rig):
    r = rig.run("drill-restart.sh", "--yes")
    assert r.returncode == 0
    assert all("--require-ssh" not in c and "--require-neo4j" not in c for c in checks_of(rig))


def test_s4_bad_drive_credentials_stop_the_drill_before_anything_is_changed(rig):
    (rig.d / "auth_rc").write_text("1")
    r = rig.run("drill-neo4j.sh", "--yes")
    assert (
        r.returncode == 1
        and "Drive credentials do not work" in r.stderr
        and "Nothing was changed" in r.stderr
    )
    assert not any(
        ln.startswith(("brew", "launchctl boot", "prod brain wipe", "prod brain rebuild"))
        for ln in rig.log()
    )
    assert json.loads((rig.d / "counts.json").read_text()) == NOTES
    (rig.d / "auth_rc").write_text(
        "0"
    )  # positive control: with working credentials the same drill passes
    assert rig.run("drill-neo4j.sh", "--yes").returncode == 0


def test_s4_the_plan_lists_the_preflight(rig):
    r = rig.run("drill-neo4j.sh", "--dry-run")
    assert "brain auth --check" in r.stdout and rig.log() == []


# ------------------------------------------------------------------ evidence files (read by scripts/dod-check.sh)
def evidence_files(rig, name):
    d = rig.d.parent / "evidence"
    return sorted(d.glob(f"{name}-*.txt")) if d.is_dir() else []


def test_a_passing_drill_writes_a_private_evidence_file(rig):
    assert rig.run("drill-neo4j.sh", "--yes").returncode == 0
    (f,) = evidence_files(rig, "drill-neo4j")
    text = f.read_text()
    assert text.startswith("RESULT: PASS\nAT: ") and "OVERALL: PASS" in text
    assert (f.stat().st_mode & 0o777) == 0o600 and (f.parent.stat().st_mode & 0o777) == 0o700
    assert rig.run("drill-restart.sh", "--yes").returncode == 0
    (g,) = evidence_files(rig, "drill-restart")
    assert g.read_text().startswith("RESULT: PASS")


def test_a_failing_drill_writes_RESULT_FAIL_and_a_dry_run_writes_nothing(rig):
    (rig.d / "rebuild.json").write_text(json.dumps({**NOTES, "notes": 100}))
    assert rig.run("drill-neo4j.sh", "--yes", "--embed-wait-s", "0").returncode == 1
    (f,) = evidence_files(rig, "drill-neo4j")
    assert f.read_text().startswith("RESULT: FAIL")
    (rig.d / "nokeep").write_text("com.agent-infra.hub")
    assert rig.run("drill-restart.sh", "--yes").returncode == 1
    assert evidence_files(rig, "drill-restart")[0].read_text().startswith("RESULT: FAIL")
    for f in evidence_files(rig, "drill-neo4j") + evidence_files(rig, "drill-restart"):
        f.unlink()
    rig.run("drill-neo4j.sh", "--dry-run")
    rig.run("drill-restart.sh", "--dry-run")
    assert not evidence_files(rig, "drill-neo4j") and not evidence_files(rig, "drill-restart")


def test_drill_lib_evidence_validates_its_arguments(tmp_path):
    t = tmp_path / "t.txt"
    t.write_text("table")
    assert lib("evidence", str(tmp_path / "e"), "../x", "0", str(t)).returncode == 2
    assert lib("evidence", str(tmp_path / "e"), "drill-neo4j", "x", str(t)).returncode == 2
    assert (
        lib(
            "evidence", str(tmp_path / "e"), "drill-neo4j", "0", str(tmp_path / "missing")
        ).returncode
        == 1
    )


# ------------------------------------------------------------------ TASK-052: Neo4j restarts are launchctl kickstart -k
def test_neo4j_restart_is_one_kickstart_of_our_agent_and_never_brew(rig):
    assert rig.run("drill-neo4j.sh", "--yes").returncode == 0
    ks = [ln for ln in rig.log() if ln.startswith("launchctl kickstart")]
    assert len(ks) == 1 and ks[0].endswith("/com.agent-infra.neo4j") and " -k " in ks[0]
    assert not any(ln.startswith("brew") for ln in rig.log())


def test_neo4j_a_failed_comeback_gets_one_more_kickstart_then_passes(rig):
    (rig.d / "kfail_first").write_text("1")  # the first kickstart leaves Neo4j down
    r = rig.run("drill-neo4j.sh", "--yes")
    assert r.returncode == 0, r.stdout + r.stderr
    assert sum(1 for ln in rig.log() if ln.startswith("launchctl kickstart")) == 2
    assert "attempt 1 of 2" in r.stderr


def test_neo4j_two_failed_kickstarts_is_a_fail_before_anything_is_wiped(rig):
    (rig.d / "kfail_first").write_text("2")
    r = rig.run("drill-neo4j.sh", "--yes")
    assert r.returncode == 1 and "after two kickstarts" in r.stderr
    assert sum(1 for ln in rig.log() if ln.startswith("launchctl kickstart")) == 2
    assert not any(
        ln.startswith("prod brain wipe") for ln in rig.log()
    )  # never wiped on a sick Neo4j


def test_neo4j_not_under_our_agent_is_refused_with_nothing_changed(rig):
    (rig.d / "loaded" / "com.agent-infra.neo4j").unlink()
    r = rig.run("drill-neo4j.sh", "--yes")
    assert r.returncode == 1 and "install-neo4j-agent.sh" in r.stderr
    assert not any(ln.startswith(("launchctl kickstart", "prod brain wipe")) for ln in rig.log())


# ------------------------------------------------------------------ TASK-055: bootout is asynchronous
def wipes(rig):
    return [ln for ln in rig.log() if ln.startswith("WIPE at")]


def test_neo4j_waits_for_a_slow_indexer_to_exit_before_the_wipe(rig):
    (rig.d / "slow_bootout").write_text(
        "1.5"
    )  # launchd returned, the process lingers (and 8711 answers) for 1.5 s
    r = rig.run("drill-neo4j.sh", "--yes", INDEXER_STOP_WAIT_S="20")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "indexer stopped" in r.stdout and len(wipes(rig)) == 1


def test_neo4j_an_indexer_that_never_exits_fails_before_any_wipe_and_still_restores_it(rig):
    (rig.d / "slow_bootout").write_text("60")
    r = rig.run("drill-neo4j.sh", "--yes", INDEXER_STOP_WAIT_S="1")
    assert r.returncode == 1 and "still running" in r.stderr and "Nothing was wiped" in r.stderr
    assert wipes(rig) == []  # the guard was never even asked
    assert not any(ln.startswith("prod brain wipe") for ln in rig.log())
    assert any(
        ln.startswith("launchctl bootstrap") and ln.endswith(f"{INDEXER}.plist") for ln in rig.log()
    )  # exit trap


def test_neo4j_a_live_pid_is_waited_for_not_just_the_port(rig, tmp_path):
    import subprocess
    import threading

    proc = subprocess.Popen(["sleep", "30"])
    (rig.d / "loaded" / INDEXER).write_text(
        str(proc.pid)
    )  # a REAL process: bootout (fake) does not kill it
    (
        rig.d / "indexer_up"
    ).unlink()  # the port is already closed; only the pid keeps the drill waiting
    killed: list[float] = []

    def reap() -> (
        None
    ):  # the process lingers 1.2 s after bootout, then exits (reaped, like launchd would)
        killed.append(time.time())
        proc.kill()
        proc.wait()

    threading.Timer(1.2, reap).start()
    r = rig.run("drill-neo4j.sh", "--yes", INDEXER_STOP_WAIT_S="20")
    assert r.returncode == 0, r.stdout + r.stderr
    (w,) = wipes(rig)
    assert (
        killed and float(w.split()[-1]) >= killed[0]
    )  # the wipe ran only after the process was gone


def test_neo4j_restore_bootstrap_retries_then_waits_for_healthz(rig):
    (rig.d / "bfail").mkdir()
    (rig.d / "bfail" / INDEXER).write_text("2")  # the first two bootstraps fail (EIO / in progress)
    r = rig.run("drill-neo4j.sh", "--yes")
    assert r.returncode == 0, r.stdout + r.stderr
    tries = [
        ln
        for ln in rig.log()
        if ln.startswith("launchctl bootstrap") and ln.endswith(f"{INDEXER}.plist")
    ]
    assert (
        len(tries) == 3
        and "healthz ok" in r.stdout
        and any(ln.startswith("probe") and "healthz" in ln for ln in rig.log())
    )
    assert INDEXER in rig.loaded()


def test_neo4j_an_indexer_that_cannot_be_started_again_is_a_fail_not_a_silent_pass(rig):
    (rig.d / "bfail").mkdir()
    (rig.d / "bfail" / INDEXER).write_text("99")
    r = rig.run("drill-neo4j.sh", "--yes")
    assert r.returncode == 1 and "could not bootstrap the indexer (3 tries)" in r.stderr
    assert "could not be started again" in r.stderr


def test_restart_drill_bootstrap_retries_a_service_that_is_still_shutting_down(rig):
    (rig.d / "bfail").mkdir()
    (rig.d / "bfail" / "com.agent-infra.hub").write_text("2")
    r = rig.run("drill-restart.sh", "--yes")
    assert r.returncode == 0, r.stdout + r.stderr
    tries = [
        ln
        for ln in rig.log()
        if ln.startswith("launchctl bootstrap") and ln.endswith("com.agent-infra.hub.plist")
    ]
    assert len(tries) == 3 and "com.agent-infra.hub" in rig.loaded()


def test_restart_leaves_a_note_while_a_job_is_off_and_none_afterwards(rig):
    """OFF-NOTES: whatever loads missing jobs again must leave the drill's alone, and load what the drill could not."""
    off = rig.d.parent / "off"
    seen = rig.d.parent / "seen"
    inner = rig.bin / "launchctl"
    spy = rig.wrapper(
        "spy",
        f'case "$1" in bootstrap) l="${{3##*/}}"; [ -f "{off}/${{l%.plist}}.json" ] && cat "{off}/${{l%.plist}}.json" >> "{seen}"; echo >> "{seen}" ;; esac\nexec "{inner}" "$@"\n',
    )
    r = rig.run("drill-restart.sh", "--yes", LAUNCHCTL=spy, AGENT_INFRA_OFF_DIR=str(off))
    assert r.returncode == 0, r.stdout + r.stderr
    during = [json.loads(x) for x in seen.read_text().splitlines() if x]
    assert len(during) == len(ALL) and all(
        n["why"] == "restart drill" and n["until"] > time.time() + 300 for n in during
    )
    assert list(off.glob("*.json")) == []
