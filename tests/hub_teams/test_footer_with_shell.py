"""With a shell of its own running, auto mode's footer has no "(shift+tab to cycle)": the empty box was read as typed in, so no ring
and no compaction was typed. The screens are as seen on the Mini (Claude Code in auto mode, 31 Dec 2026)."""

from __future__ import annotations

import pytest

from hub_teams import dialogs, screen, typeonce

RULE = "─" * 100
NAMED = "─" * 80 + " agent-x ─"
SHELL = "  ⏵⏵ auto mode on · 1 shell · ↓ to manage"
BUSY_SHELL = "  ⏵⏵ auto mode on · 3 shells · esc to interrupt · ↓ to manage"


def pane(box: str, footer: str = SHELL, above: str = "✻ Churned for 10s · done 9:27 PM · 1 shell still running") -> str:  # fmt: skip
    return f"{above}\n\n{NAMED}\n{box}\n{RULE}\n{footer}\n"


def test_an_empty_box_over_this_footer_may_be_typed_into():
    empty = pane("❯\xa0")
    assert dialogs.at_prompt(empty) and dialogs.empty_prompt(empty)
    assert screen.blocker(empty) == ""
    assert typeonce.why_not(empty) == "" and typeonce.why_not(empty, allow_busy=True) == ""


@pytest.mark.parametrize(
    "box",
    [
        "❯ Check your hub inbox",
        "❯ \n  and a second line of it",
        "❯ first line\n\n  third line",
    ],
)
def test_a_box_with_typed_text_is_still_never_typed_into(box):
    assert screen.blocker(pane(box)) == "input_not_empty"
    assert typeonce.why_not(pane(box), allow_busy=True) == "input_not_empty"


def test_a_running_turn_with_shells_is_still_busy():
    busy = pane("❯\xa0", BUSY_SHELL, above="✻ Working… (12s · ↓ 1.2k tokens)")
    assert screen.blocker(busy) == "busy"
    assert screen.blocker(pane("❯\xa0", BUSY_SHELL, above="⏺ Done.")) == "busy"  # the footer alone


def test_a_question_on_screen_is_still_never_typed_into():
    asked = " Do you want to proceed?\n ❯ 1. Yes\n   2. No\n\n Esc to cancel\n"
    assert screen.blocker(asked) == "dialog"
    assert screen.blocker(asked + SHELL + "\n") != ""  # even with the footer drawn under it
    assert typeonce.why_not(asked + SHELL + "\n", allow_busy=True) != ""


def test_words_about_auto_mode_in_the_conversation_are_not_a_footer():
    asked = (
        " Do you want to proceed?\n ❯ 1. Yes\n   2. No\n  is auto mode on here\n Esc to cancel\n"
    )
    assert dialogs.showing_dialog(asked)
