"""Pure policy rules: compaction thresholds, stagger, cooldown; usage pause/resume; quiet hours; hard stop."""

import json
import time

import pytest

from hub_teams import dialogs, policies
from hub_teams.spec import Member, Policies

LEAD = Member("l", "Lead", "lead", None, "sonnet")
ENG = Member("e", "Eng", "engineer", "l", "haiku")
NOW = 1_000_000.0
P = Policies()


@pytest.mark.parametrize(
    "m,pct,idle,stagger,want",
    [
        (LEAD, 54, True, False, "none"),
        (LEAD, 55, True, False, "compact"),
        (LEAD, 80, False, False, "none"),  # never mid-step
        (ENG, 60, True, True, "none"),  # stagger: another member is compacting
        (ENG, 60, True, False, "compact"),
    ],
)
def test_compaction_thresholds(m, pct, idle, stagger, want):
    assert policies.compaction_decision(m, pct, idle, P, NOW, 0, stagger).kind == want


def test_compaction_modes_and_overrides():
    rot = Policies(compaction_mode="rotate")
    assert policies.compaction_decision(ENG, 60, True, rot, NOW, 0, False).kind == "rotate"
    off = Policies(compaction_lead="off", compaction_members="off")
    assert policies.compaction_decision(LEAD, 99, True, off, NOW, 0, False).kind == "none"
    assert (
        policies.compaction_decision(ENG, 99, True, off, NOW, 0, False).reason == "compaction off"
    )
    custom = Policies(compaction_members_pct=70)
    assert policies.compaction_decision(ENG, 65, True, custom, NOW, 0, False).kind == "none"
    lead_decides = Policies(compaction_members="lead")
    assert (
        policies.compaction_decision(ENG, 60, True, lead_decides, NOW, 0, False).kind == "none"
    )  # the lead decides, below the emergency level
    assert (
        policies.compaction_decision(ENG, 75, True, lead_decides, NOW, 0, False).kind == "compact"
    )  # emergency guard
    boundary = Policies(compaction_lead="boundary")
    assert policies.compaction_decision(LEAD, 41, True, boundary, NOW, 0, False).kind == "compact"
    assert policies.compaction_decision(LEAD, 41, False, boundary, NOW, 0, False).kind == "none"


def test_compaction_cooldown():
    assert (
        policies.compaction_decision(ENG, 90, True, P, NOW, NOW - 100, False).reason
        == "compacted <10 min ago"
    )
    assert policies.compaction_decision(ENG, 90, True, P, NOW, NOW - 700, False).kind == "compact"


def usage(pct, resets, captured=NOW, weekly=None):
    return policies.Usage(pct, resets, weekly, NOW + 86400 if weekly else None, captured)


def test_usage_pause_at_threshold_resume_after_reset():
    d = policies.usage_decision(usage(95, NOW + 600), P, None, NOW)
    assert d.kind == "pause" and d.resume_at == NOW + 660 and "95%" in d.reason  # reset + 60 s
    assert policies.usage_decision(usage(94, NOW + 600), P, None, NOW).kind == "none"
    assert (
        policies.usage_decision(usage(99, NOW + 600), Policies(usage_monitor=False), None, NOW).kind
        == "none"
    )
    paused = {"reason": "x", "resume_at": NOW + 660}
    assert (
        policies.usage_decision(usage(10, NOW + 600), P, paused, NOW + 100).kind == "none"
    )  # still waiting for the reset
    assert policies.usage_decision(usage(10, NOW + 600), P, paused, NOW + 661).kind == "resume"
    manual = {"reason": "manual", "resume_at": 0.0}
    assert (
        policies.usage_decision(None, P, manual, NOW + 10**6).kind == "none"
    )  # a manual pause never auto-resumes


def test_usage_needs_fresh_data_and_weekly_guard():
    assert policies.usage_decision(None, P, None, NOW).reason == "no fresh usage data"
    assert (
        policies.usage_decision(usage(99, NOW + 1, captured=NOW - 5000), P, None, NOW).kind
        == "none"
    )  # stale file: never guess
    wk = Policies(weekly_guard_pct=90)
    d = policies.usage_decision(usage(10, NOW + 60, weekly=91), wk, None, NOW)
    assert d.kind == "pause" and "weekly" in d.reason and d.resume_at > NOW + 86000


def test_read_usage_file(tmp_path):
    f = tmp_path / "u.json"
    assert policies.read_usage(f) is None
    f.write_text(
        json.dumps(
            {
                "captured_at": 5,
                "rate_limits": {"five_hour": {"used_percentage": 12.5, "resets_at": 99}},
            }
        )
    )
    u = policies.read_usage(f)
    assert u and u.five_hour_pct == 12.5 and u.five_hour_resets_at == 99 and u.weekly_pct is None
    f.write_text("not json")
    assert policies.read_usage(f) is None


def test_context_pct(tmp_path):
    t = tmp_path / "s.jsonl"
    t.write_text(
        json.dumps({"type": "assistant", "message": {"model": "claude-sonnet-5-5", "usage": {"input_tokens": 1, "cache_creation_input_tokens": 99, "cache_read_input_tokens": 99_900}}}) + "\n"
        + json.dumps({"type": "assistant", "isSidechain": True, "message": {"usage": {"input_tokens": 190_000}}}) + "\n"
    )  # fmt: skip
    assert (
        policies.context_pct(t) == 10.0
    )  # 100k tokens of the 5.x family's 1M window (the old 200k assumption said 50)
    assert (
        policies.context_pct(tmp_path / "none") is None
    )  # unreadable = unknown, not 0 and not a guess


def test_quiet_hours_and_hard_stop():
    at = lambda h, mi: time.mktime((2026, 11, 24, h, mi, 0, 0, 0, -1))  # noqa: E731
    assert policies.in_quiet_hours("23:00-07:00", at(23, 30)) and policies.in_quiet_hours(
        "23:00-07:00", at(3, 0)
    )
    assert not policies.in_quiet_hours("23:00-07:00", at(12, 0)) and not policies.in_quiet_hours(
        "23:00-07:00", at(7, 0)
    )
    assert not policies.in_quiet_hours("09:00-17:00", at(8, 59)) and policies.in_quiet_hours(
        "09:00-17:00", at(9, 0)
    )
    assert policies.past_hard_stop("2026-11-24T05:00", at(5, 0)) and not policies.past_hard_stop(
        "2026-11-24T05:00", at(4, 59)
    )
    assert not policies.past_hard_stop("", at(5, 0)) and not policies.past_hard_stop(
        "garbage", at(5, 0)
    )
    assert (
        policies.busy_allowed(Policies(max_busy=2), 1)
        and not policies.busy_allowed(Policies(max_busy=2), 2)
        and policies.busy_allowed(P, 99)
    )


def test_pane_busy_signals():
    assert policies.pane_busy("x\n✢ Architecting… (3m 58s · esc to interrupt)\n")
    assert policies.pane_busy(
        "✢ Working… (1s · esc to interrupt)\n" + "\n" * 30
    )  # blank rows below do not hide it
    assert not policies.pane_busy("done\n❯ \n") and not policies.pane_busy(
        "✢ Working… (1s)\n" + "line\n" * 20
    )


# ---------------------------------------------------------------- dialogs (the same screens the Jarvis supervisor handles)
MCP = "  3 new MCP servers found in this project\n  ❯ [{a}] hub\n    [{b}] brain\n       Enable selected\n Space to select"


def test_dialog_answers():
    keys: list[str] = []
    nap = lambda s: None  # noqa: E731
    assert dialogs.answer_once(
        "Quick safety\n ❯ No, exit\n   Yes, I trust this folder", keys.append, nap
    ) == "trust" and keys == ["Down", "Enter"]
    keys.clear()
    assert dialogs.answer_once(
        "WARNING bypass\n ❯ No, exit\n    Yes, I accept", keys.append, nap
    ) == "trust" and keys == ["Down", "Enter"]
    keys.clear()
    assert dialogs.answer_once(MCP.format(a="✔", b=" "), keys.append, nap) == "mcp"
    assert keys == [
        "Down",
        "Space",
        "Down",
        "Enter",
    ]  # never a bare Enter on a row (it would untick it)
    keys.clear()
    assert dialogs.answer_once(
        "❯ 1. I am using this for local development\n  2. Exit", keys.append, nap
    ) == "channels" and keys == ["Enter"]
    assert dialogs.answer_once("❯ \n  ⏵⏵ bypass permissions on", keys.append, nap) == ""


def test_settle_walks_a_whole_restart():
    screens = [
        "No, exit\nYes, I trust",
        "No, exit\nYes, I accept",
        MCP.format(a="✔", b="✔"),
        "I am using this for local development\nExit",
        "❯\n bypass permissions on",
        "❯\n bypass permissions on",
    ]
    i = {"n": 0}
    seen: list[str] = []

    def key(k):
        if k == "Enter":
            i["n"] += 1

    ok = dialogs.settle(
        lambda: screens[min(i["n"], len(screens) - 1)],
        key,
        sleep=lambda s: None,
        poll=0,
        on_dialog=seen.append,
    )
    assert ok and seen == ["trust", "trust", "mcp", "channels"]
    assert not dialogs.settle(
        lambda: "still loading", key, sleep=lambda s: None, poll=0, timeout=0.01
    )
