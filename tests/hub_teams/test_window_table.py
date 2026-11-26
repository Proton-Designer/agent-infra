"""TASK-194: the ONE model -> context-window table (hub_teams.policies.window_for), used by the supervisor and by hub_channel's self-report."""

from __future__ import annotations

import pytest

from hub_teams import policies


@pytest.fixture(autouse=True)
def _no_override(monkeypatch):
    for k in policies.WINDOW_ENV:
        monkeypatch.delenv(k, raising=False)


@pytest.mark.parametrize(
    ("model", "want"),
    [
        ("claude-opus-5-5", 1_000_000),
        ("claude-sonnet-5-5", 1_000_000),
        ("claude-haiku-5-5", 1_000_000),
        ("claude-fable-5-2", 1_000_000),
        ("claude-opus-5", 1_000_000),
        ("claude-opus-5-5[1m]", 1_000_000),
        ("claude-sonnet-4-5[1m]", 1_000_000),  # the 1M beta of an older model
        ("claude-haiku-4-5", 200_000),
        ("claude-haiku-4-5-20251001", 200_000),
        ("claude-sonnet-4-5", 200_000),
        ("claude-sonnet-4-5-20250929", 200_000),
        ("claude-opus-4-5", 200_000),
        ("claude-opus-4-1", 200_000),
        ("claude-sonnet-4-20250514", 200_000),
        ("claude-3-5-haiku-20241022", 200_000),
        ("claude-3-7-sonnet-20250219", 200_000),
        # never guessed: unknown ids, other vendors, an empty or odd value
        ("claude-opus-4-6", None),
        ("claude-haiku-3", None),
        ("claude-sonnet-6-0", None),
        ("gpt-5", None),
        ("<synthetic>", None),
        ("", None),
    ],
)
def test_each_model_id_has_its_window_or_is_unknown(model, want):
    assert policies.window_for(model) == want


def test_the_operator_override_wins_for_every_model_and_a_bad_value_is_ignored(monkeypatch):
    monkeypatch.setenv("AGENT_CTX_WINDOW", "500000")
    assert (
        policies.window_for("claude-haiku-4-5") == 500_000
        and policies.window_for("gpt-5") == 500_000
    )
    monkeypatch.setenv("AGENT_CTX_WINDOW", "lots")
    monkeypatch.delenv("TEAM_CTX_WINDOW", raising=False)
    assert policies.window_for("claude-haiku-4-5") == 200_000
    monkeypatch.setenv("TEAM_CTX_WINDOW", "123456")  # the older name still works
    assert policies.window_for("") == 123_456


def test_context_from_lines_takes_the_last_main_thread_assistant_usage():
    import json

    def line(model, tok, side=False):
        return json.dumps(
            {
                "type": "assistant",
                "isSidechain": side,
                "message": {
                    "model": model,
                    "usage": {"input_tokens": 1, "cache_read_input_tokens": tok},
                },
            }
        )

    assert policies.context_from_lines(
        [line("m1", 100), line("m2", 300), line("m3", 9999, side=True), "not json"]
    ) == (301, "m2")
    assert policies.context_from_lines(["", "{}"]) == (0, "")


def test_synthetic_and_zero_usage_lines_do_not_hide_the_last_real_reply():
    """TASK-194b: Claude Code writes `<synthetic>` assistant lines with zero usage (an API error, an interrupted turn)."""
    import json

    def line(model, tok):
        return json.dumps(
            {
                "type": "assistant",
                "message": {
                    "model": model,
                    "usage": {"input_tokens": 0, "cache_read_input_tokens": tok},
                },
            }
        )

    real, synth = line("claude-sonnet-5-5", 300_000), line("<synthetic>", 0)
    assert policies.context_from_lines([real, synth]) == (300_000, "claude-sonnet-5-5")
    assert policies.context_from_lines([real, synth, synth]) == (300_000, "claude-sonnet-5-5")
    assert policies.context_from_lines([real, line("claude-sonnet-5-5", 0)]) == (
        300_000,
        "claude-sonnet-5-5",
    )  # a zero-usage real model line too
    assert policies.context_from_lines([real, line("<synthetic>", 5)]) == (
        300_000,
        "claude-sonnet-5-5",
    )  # and a synthetic line is never a measurement
    assert policies.context_from_lines([synth, synth]) == (0, "")
