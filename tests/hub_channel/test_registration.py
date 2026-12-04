"""CHANNEL-PLUGIN: a session counts as carrying a channel only when its Claude was started to listen; otherwise the pusher stays off and
the doorbell and hook drain remain (the fallback)."""

from __future__ import annotations

from hub_channel.registration import detect

ON = {"HUB_CHANNEL_PUSH": "1"}


def claude(command: str):
    """parents(): our parent is `uv`, its parent is Claude with this command line."""
    table = {10: (20, "uv run python -m hub_channel"), 20: (1, command)}
    return lambda pid: table.get(pid, (0, ""))


def test_the_plugin_channel_counts_when_started_with_the_flag_and_allowed():
    r = detect(
        ON,
        10,
        claude("/x/claude --channels plugin:agent-hub@agent-infra --model sonnet"),
        managed="",
    )
    assert (r.wanted, r.registered, r.via, r.reason) == (True, True, "plugin", "")


def test_the_plugin_channel_without_the_managed_file_is_wanted_but_not_registered():
    r = detect(
        ON,
        10,
        claude("/x/claude --channels plugin:agent-hub@agent-infra"),
        managed="managed settings file missing",
    )
    assert (r.wanted, r.registered, r.via) == (True, False, "plugin") and "missing" in r.reason


def test_the_development_flag_counts_as_before():
    r = detect(
        ON,
        10,
        claude("/x/claude --mcp-config a.json --dangerously-load-development-channels server:hub"),
    )
    assert (r.wanted, r.registered, r.via) == (True, True, "dev")


def test_a_claude_started_without_any_channel_flag_is_not_registered_and_says_so():
    r = detect(ON, 10, claude("/x/claude --model sonnet"))
    assert (r.wanted, r.registered) == (True, False) and r.reason == "started without --channels"


def test_a_session_that_never_asked_for_push_is_not_wanted():
    assert (
        detect(
            {}, 10, claude("/x/claude --channels plugin:agent-hub@agent-infra"), managed=""
        ).wanted
        is False
    )


def test_a_harness_without_a_claude_above_it_pushes_as_it_always_did():
    r = detect(ON, 10, lambda pid: (0, "some other process"))
    assert (r.wanted, r.registered) == (True, True)


def test_a_server_started_by_a_test_runner_inside_an_agent_pane_does_not_read_that_panes_claude():
    """eng2 MUST: pytest inside a Claude pane: the nearest `claude` has no --channels flag, but it did not start this server."""
    table = {
        10: (20, "/venv/bin/python -m pytest tests/hub_channel"),
        20: (30, "-zsh"),
        30: (1, "/x/claude --model sonnet"),
    }
    r = detect(ON, 10, lambda pid: table.get(pid, (0, "")))
    assert (r.wanted, r.registered) == (
        True,
        True,
    )  # nothing of Claude Code's started it: it pushes as the harness always did
    table[10] = (30, "uv run python -m hub_channel")  # the real chain: uv, then Claude
    assert detect(ON, 10, lambda pid: table.get(pid, (0, ""))).registered is False
