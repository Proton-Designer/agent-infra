"""scripts/hub-load.py (TASK-074): the verdict logic, the safety guards, and a tiny real run against its own dev hub."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "hub-load.py"
SPEC = importlib.util.spec_from_file_location("hub_load", SCRIPT)
assert SPEC and SPEC.loader
hl = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(hl)


def run(
    *args: str, env: dict[str, str] | None = None, timeout: int = 120
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        env={**os.environ, **(env or {})},
    )


# ---- logic ----


def test_percentile_nearest_rank():
    v = [float(i) for i in range(1, 101)]
    assert (
        hl.percentile(v, 50) == 50
        and hl.percentile(v, 95) == 95
        and hl.percentile(v, 99) == 99
        and hl.percentile(v, 100) == 100
    )
    assert hl.percentile([3.0], 95) == 3.0
    with pytest.raises(ValueError):
        hl.percentile([], 50)


def test_plan_sends_spreads_senders_and_never_sends_to_oneself():
    plan = hl.plan_sends(20, 200)
    assert len(plan) == 200 and all(s != r for _, s, r in plan)
    per_sender = [sum(1 for _, s, _ in plan if s == a) for a in range(20)]
    assert set(per_sender) == {10}
    assert (
        len({(s, r) for _, s, r in plan}) == 200 - 0 or len({r for _, s, r in plan if s == 0}) == 10
    )  # recipients rotate
    assert len(hl.plan_sends(2, 5)) == 5 and all(
        {s, r} == {0, 1} for _, s, r in hl.plan_sends(2, 5)
    )
    with pytest.raises(ValueError):
        hl.plan_sends(1, 3)


def base(**kw):
    d = dict(
        latencies=[0.01] * 20, sent_ok=20, expected=20, duplicates=0, rate_limited=0, errors=[]
    )
    return {**d, **kw}


def test_summarize_passes_a_clean_run_and_fails_each_defect():
    assert hl.summarize(**base())["pass"] is True  # positive control
    assert hl.summarize(**base(latencies=[0.01] * 18 + [1.5, 1.6]))["pass"] is False  # p95 over 1 s
    assert hl.summarize(**base(latencies=[0.01] * 19))["lost"] == 1  # one delivery missing
    assert hl.summarize(**base(latencies=[0.01] * 19))["pass"] is False
    assert hl.summarize(**base(duplicates=1))["pass"] is False
    assert hl.summarize(**base(errors=["send 3: 500: internal error"]))["pass"] is False
    assert (
        hl.summarize(**base(latencies=[], expected=0, sent_ok=0))["pass"] is False
    )  # nothing delivered is not a pass


def test_rate_limits_are_reported_but_are_not_failures():
    r = hl.summarize(**base(rate_limited=7))
    assert r["pass"] is True and r["rate_limited"] == 7
    assert "429" in hl.table(
        {
            **r,
            "mode": "dev",
            "agents": 2,
            "msgs": 9,
            "rss_before_mb": None,
            "rss_after_mb": None,
            "wall_s": 1.0,
        }
    )


def test_hop_breaker_blocks_are_reported_but_are_not_failures():
    r = hl.summarize(**base(hop_blocked=4))
    assert r["pass"] is True and r["hop_blocked"] == 4


def test_p95_exactly_at_the_limit_fails_and_just_under_passes():
    assert hl.summarize(**base(latencies=[1.0] * 20))["pass"] is False
    assert hl.summarize(**base(latencies=[0.999] * 20))["pass"] is True


# ---- safety ----


def test_an_existing_hub_is_never_touched_without_i_mean_prod(tmp_path):
    r = run(
        "--url", "http://127.0.0.1:1"
    )  # nothing listens there: if it connected we would see a different error/exit
    assert r.returncode == 2 and "--i-mean-prod" in r.stderr
    assert run("--i-mean-prod").returncode == 2
    assert run("--url", "http://127.0.0.1:1", "--dev").returncode == 2
    r = run("--url", "http://127.0.0.1:1", "--i-mean-prod")
    assert r.returncode == 2 and "--tokens-file" in r.stderr  # and no tokens on argv


def test_tokens_file_must_be_private_and_hold_two_tokens(tmp_path):
    f = tmp_path / "t"
    f.write_text("a\nb\n")
    f.chmod(0o644)
    with pytest.raises(SystemExit, match="0600"):
        hl.read_tokens(str(f))
    f.chmod(0o600)
    assert hl.read_tokens(str(f)) == ["a", "b"]
    f.write_text("only-one\n")
    with pytest.raises(SystemExit, match="at least 2"):
        hl.read_tokens(str(f))


def test_usage_errors():
    assert hl.usage_error(hl.parse(["--agents", "1"]))
    assert hl.usage_error(hl.parse([])) is None


# ---- a real tiny run against the script's own dev hub ----


def test_tiny_dev_run_passes_and_never_uses_the_callers_hub_settings(tmp_path):
    sentinel = tmp_path / "must-not-exist" / "hub.db"
    out = tmp_path / "res.json"
    r = run(
        "--agents",
        "3",
        "--msgs",
        "10",
        "--out",
        str(out),
        env={"HUB_DB_PATH": str(sentinel), "HUB_PORT": "8700"},
    )
    assert r.returncode == 0, r.stdout + r.stderr
    res = json.loads(out.read_text())
    assert res["pass"] is True and res["mode"] == "dev" and res["lost"] == 0 and res["errors"] == 0
    assert (
        res["delivered"] == res["expected_deliveries"] == 12
    )  # 10 DMs + the room fan-out to the 2 others
    assert res["p95_ms"] < 1000 and res["rss_before_mb"] and res["rss_after_mb"]
    assert "PASS" in r.stdout
    assert not sentinel.parent.exists()  # the HUB_* variables of the caller were not used


def test_the_hubs_own_send_limit_shows_up_as_429s_not_as_a_failure(tmp_path):
    out = tmp_path / "res.json"
    r = run(
        "--agents", "2", "--msgs", "80", "--out", str(out), "--drain-s", "5"
    )  # 40 sends per agent > 30/min
    assert r.returncode == 0, r.stdout + r.stderr
    res = json.loads(out.read_text())
    assert (
        res["rate_limited"] > 0 and res["errors"] == 0 and res["lost"] == 0 and res["pass"] is True
    )
