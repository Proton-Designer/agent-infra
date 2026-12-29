"""TASK-040: the no-API-key (subscription Agent SDK credit) path and the persisted daily run cap."""

from __future__ import annotations

import asyncio
import json
import os
import stat

import pytest

from tests.mini_worker.test_worker import FakeRunner, open_stack
from workers.mini_worker.config import ConfigError, Settings, from_env, ledger_path, resolve_api_env
from workers.mini_worker.ledger import DAY_S, LedgerError, RunLedger
from workers.mini_worker.worker import Worker


def test_subscription_is_the_default_and_the_child_never_gets_an_api_key(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-parent-key-should-not-leak")
    monkeypatch.setattr("workers.mini_worker.config.keychain", lambda *a: "sk-ant-keychain-key")
    s = from_env({})
    assert s.auth_mode == "subscription" and s.max_runs_per_day == 30
    env = resolve_api_env(s)
    # blanked (so the CLI cannot fall back to API billing even if the parent has a key), hub token blanked too
    assert env["ANTHROPIC_API_KEY"] == "" and env["ANTHROPIC_AUTH_TOKEN"] == ""
    assert env["HUB_WORKER_TOKEN"] == "" and "CLAUDE_CONFIG_DIR" not in env
    assert "sk-ant" not in json.dumps(env)


def test_the_config_dir_is_passed_when_set_and_api_key_mode_still_works(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr("workers.mini_worker.config.keychain", lambda *a: "sk-ant-keychain-key")
    sub = resolve_api_env(from_env({"HUB_WORKER_CLAUDE_CONFIG_DIR": "~/.claude-worker"}))
    assert sub["CLAUDE_CONFIG_DIR"] == os.path.expanduser("~/.claude-worker")
    api = resolve_api_env(from_env({"HUB_WORKER_AUTH": "api_key"}))
    assert api["ANTHROPIC_API_KEY"] == "sk-ant-keychain-key"
    with pytest.raises(ConfigError):
        from_env({"HUB_WORKER_AUTH": "oauth-token-please"})


def test_ledger_counts_persists_and_ages_out(tmp_path):
    t = [1_000_000.0]
    path = tmp_path / "state" / "runs.json"
    led = RunLedger(path, 3, wall=lambda: t[0])
    assert led.allowed()
    for _ in range(3):
        led.record()
        t[0] += 60
    assert not led.allowed() and led.count() == 3
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not RunLedger(path, 3, wall=lambda: t[0]).allowed()  # a restart does not reset the day
    t[0] += DAY_S  # the oldest runs age out
    assert RunLedger(path, 3, wall=lambda: t[0]).allowed()


def test_a_corrupt_ledger_fails_closed_and_an_unwritable_one_does_not_crash(tmp_path):
    bad = tmp_path / "runs.json"
    bad.write_text("{not json")
    assert not RunLedger(bad, 5).allowed()
    ro = tmp_path / "ro"
    ro.mkdir()
    ro.chmod(0o500)
    try:
        led = RunLedger(ro / "sub" / "runs.json", 2)
        led.record()  # cannot write: must not raise
        assert led.count() == 1
    finally:
        ro.chmod(0o700)


def test_ledger_path_defaults_next_to_the_scratch_dir(tmp_path):
    s = Settings(cwd=tmp_path / "worker-cwd")
    assert ledger_path(s) == tmp_path / "worker-runs.json"
    assert ledger_path(Settings(state_file=str(tmp_path / "x.json"))) == tmp_path / "x.json"


async def test_daily_run_cap_leaves_extra_tasks_unclaimed_and_survives_a_restart(tmp_path):
    async with open_stack(tmp_path) as st:
        ids = [(await st.post_task(title=f"t{i}"))["id"] for i in range(3)]
        path = tmp_path / "runs.json"

        def worker() -> tuple[Worker, FakeRunner]:
            runner = FakeRunner()
            w, _ = st.worker(runner)
            w.ledger = RunLedger(path, 2)
            return w, runner

        w, runner = worker()
        assert await w.handle(await st.envelope(ids[0])) == "completed"
        assert await w.handle(await st.envelope(ids[1])) == "completed"
        assert await w.handle(await st.envelope(ids[2])) == "rate_limited"
        assert (await st.task_row(ids[2]))["state"] == "submitted"  # still claimable elsewhere
        w2, runner2 = worker()  # the worker restarts: the day's count is still 2
        assert await w2.handle(await st.envelope(ids[2])) == "rate_limited"
        assert runner2.calls == [] and len(runner.calls) == 2


async def test_a_failed_run_still_counts_against_the_day(tmp_path):
    from workers.mini_worker.runner import Outcome

    async with open_stack(tmp_path) as st:
        a = (await st.post_task(title="a"))["id"]
        b = (await st.post_task(title="b"))["id"]
        w, _ = st.worker(FakeRunner(Outcome(False, code="agent_error")))
        w.ledger = RunLedger(tmp_path / "r.json", 1)
        assert await w.handle(await st.envelope(a)) == "failed"
        assert await w.handle(await st.envelope(b)) == "rate_limited"


# --------------------------------------------------------------------------- TASK-040b
@pytest.mark.parametrize(
    "name",
    [
        "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN",
        "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "ANTHROPIC_BASE_URL",
    ],
)  # fmt: skip
def test_s3_every_auth_provider_endpoint_switch_is_blanked_in_subscription_mode(monkeypatch, name):
    monkeypatch.setenv(name, "1")  # the parent environment has it
    env = resolve_api_env(from_env({}))
    assert env[name] == ""  # the SDK merges env over the parent's, so blank = off
    api = resolve_api_env(from_env({"HUB_WORKER_AUTH": "api_key"}))
    assert name not in api or name == "ANTHROPIC_API_KEY"  # api_key mode does not touch the others


def test_s1_the_ledger_must_be_writable_at_startup(tmp_path, ordinary_permissions):
    ok = tmp_path / "state" / "runs.json"
    RunLedger(ok, 5).verify_writable()
    assert json.loads(ok.read_text()) == {"runs": []} and stat.S_IMODE(ok.stat().st_mode) == 0o600
    ro = tmp_path / "ro"
    ro.mkdir()
    ro.chmod(0o500)
    try:
        with pytest.raises(LedgerError) as e:
            RunLedger(ro / "sub" / "runs.json", 5).verify_writable()
        assert "persistent daily run cap" in str(e.value) and str(ro) not in str(e.value)
    finally:
        ro.chmod(0o700)


def test_s1_a_later_save_failure_is_logged_once_not_silent(tmp_path, caplog, ordinary_permissions):
    import logging

    caplog.set_level(logging.ERROR)
    ro = tmp_path / "ro"
    ro.mkdir()
    ro.chmod(0o500)
    try:
        led = RunLedger(ro / "sub" / "runs.json", 9)
        for _ in range(3):
            led.record()  # never raises mid-run
        errs = [r for r in caplog.records if "NOT saved" in r.getMessage()]
        assert len(errs) == 1 and led.count() == 3  # one ERROR, not one per run
    finally:
        ro.chmod(0o700)


async def test_s1_the_worker_exits_2_at_startup_when_the_ledger_cannot_be_written(
    tmp_path, monkeypatch, ordinary_permissions
):
    from workers.mini_worker import __main__ as m

    ro = tmp_path / "ro"
    ro.mkdir()
    ro.chmod(0o500)
    for k, v in {
        "HUB_WORKER_TOKEN": "tok", "HUB_WORKER_STATE_FILE": str(ro / "x" / "runs.json"),
        "HUB_WORKER_CWD": str(tmp_path / "cwd"),
    }.items():  # fmt: skip
        monkeypatch.setenv(k, v)
    try:
        # hard timeout: without the startup check amain() would run the real worker loop forever (it hung a mutation run)
        assert (
            await asyncio.wait_for(m.amain(), timeout=20) == 2
        )  # before any hub call: nothing was claimed
    finally:
        ro.chmod(0o700)
    assert not (tmp_path / "cwd").exists()  # it stopped before even creating the scratch dir


def test_the_default_config_dir_is_never_passed_explicitly_and_user_is_always_present(monkeypatch):
    """Measured on claude 2.1.330: setting CLAUDE_CONFIG_DIR even to ~/.claude, or running without USER, makes the CLI
    say "Not logged in" (the Keychain login is found by USER and keyed off the variable being unset)."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    for d in ("~/.claude", os.path.expanduser("~/.claude"), "~/.claude/"):
        assert "CLAUDE_CONFIG_DIR" not in resolve_api_env(
            from_env({"HUB_WORKER_CLAUDE_CONFIG_DIR": d})
        )
    monkeypatch.delenv("USER", raising=False)
    monkeypatch.delenv("LOGNAME", raising=False)
    env = resolve_api_env(from_env({}))
    assert (
        env["USER"] and env["LOGNAME"] == env["USER"]
    )  # from the passwd entry when the job has none
    monkeypatch.setenv("USER", "someone")
    monkeypatch.setenv("LOGNAME", "someone")
    env = resolve_api_env(from_env({}))
    assert (
        "USER" not in env and "LOGNAME" not in env
    )  # the parent's own values pass through untouched
