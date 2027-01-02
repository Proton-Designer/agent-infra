"""DIALOG-KIND: what a member's dialog is, so the one message about it says the truth. Nothing is ever typed.

Where the panes come from: PERMISSION_READ and TRUST_* are captures of real panes (Claude Code 2.1.33x), paths replaced. There was
no capture of a question picker or of a Bash permission box: those two are built from the strings and layout of 2.1.332."""

from __future__ import annotations

import pytest

from hub_teams import dialogs
from hub_teams.supervisor import dialog_line

RULE = "─" * 100 + "\n"
DASHES = "╌" * 100 + "\n"
INPUT_BOX = RULE + "❯ \n" + RULE + "  ⏵⏵ bypass permissions on (shift+tab to cycle)\n"

QUESTION = (
    "⏺ One thing is yours to decide.\n"
    + RULE
    + """ ☐ Drill

 When should the graph rebuild drill run?

 ❯ 1. Tonight
      It wipes and rebuilds the graph.
   2. At the weekend
      Nothing else changes.
   3. Type something.
"""
    + RULE
    + """   4. Chat about this

 Enter to select · ↑/↓ to navigate · Esc to cancel
"""
)
PERMISSION_READ = (
    RULE
    + " Read outside the working directories\n"
    + DASHES
    + " Read(/Users/someone/Library/hub/attachments/secret-file-name)\n"
    + DASHES
    + """ Auto mode and the sandbox read outside the working directories without asking. Yes or No answers for this read; the rest is
 for later reads.
 Allow this read outside the working directories?
 ❯ 1. Yes, and keep allowing any reads outside the working directories
   2. No, and block reads outside the working directories from now on
   3. No, and ask again next time
   4. Yes, but ask again next time
 Esc to cancel · Tab to amend
"""
)
PERMISSION_BASH = (
    RULE
    + """ Bash command

   curl -H "Authorization: Bearer hunter2secret" https://example.invalid
   Fetch a page

 Do you want to proceed?
 ❯ 1. Yes
   2. Yes, and don't ask again for curl commands
   3. No, and tell Claude what to do differently (esc)

 Esc to cancel · Tab to amend · ctrl+e to explain
"""
)
TRUST_LONG = (
    RULE
    + """ Accessing workspace:
 /private/tmp/somewhere
 Quick safety check: Is this a project you created or one you trust? (Like your own code, a well-known open source project, or
 work from your team). If not, take a moment to review what's in this folder first.
 Claude Code'll be able to read, edit, and execute files here.
 Security guide
 ❯ No, exit
   Yes, I trust this folder
 Enter to confirm · Esc to cancel
"""
)
CHANNELS = (
    RULE
    + """  WARNING: Loading development channels
  Channels: server:other
  ❯ 1. I am using this for local development
    2. Exit
  Enter to confirm · Esc to cancel
"""
)
MODEL_PICKER = (
    RULE
    + """ Select model
 ❯ 1. Default
   2. Opus
 Enter to select · ↑/↓ to navigate · Esc to cancel
"""
)


@pytest.mark.parametrize(
    ("pane", "kind", "tool"),
    [
        (QUESTION, "question", ""),
        (PERMISSION_READ, "permission", "Read outside the working directories"),
        (PERMISSION_BASH, "permission", "Bash command"),
        ("Do you want to proceed?\n❯ 1. Yes\n  2. No\nEsc to cancel", "permission", ""),
        (TRUST_LONG, "trust", ""),
        (CHANNELS, "other", ""),
        (MODEL_PICKER, "other", ""),  # a picker that is no question
        ("Something new\n Enter to continue", "other", ""),
        (INPUT_BOX, "", ""),
        # the same words quoted in a transcript, above the input box: no dialog at all
        ("⏺ The screen said:\n" + QUESTION + "⏺ done\n" + INPUT_BOX, "", ""),
    ],
)
def test_each_dialog_is_known_by_its_own_structure(pane, kind, tool):
    assert dialogs.dialog_kind(pane) == (kind, tool)


def test_the_message_says_what_the_member_waits_for():
    who, window = "lead (Team lead)", "agent-infra:lead"
    assert dialog_line(who, window, "question", "", True) == (
        "lead (Team lead) asked you a question and is waiting for your answer in tmux window agent-infra:lead (or answer in chat)."
    )
    assert dialog_line(who, window, "question", "", False) == (
        "lead (Team lead) asked a question and is waiting for an answer in tmux window agent-infra:lead."
    )
    assert dialog_line(who, window, "permission", "Bash command", True) == (
        "lead (Team lead) is stuck at a permission prompt (Bash command) in tmux window agent-infra:lead."
        " It needs Allow or Deny there."
    )
    assert "prompt in tmux window" in dialog_line(who, window, "permission", "", False)
    today = "lead (Team lead) has been waiting at a dialog for 2 minutes in tmux window agent-infra:lead. It needs a keypress there."
    assert (
        dialog_line(who, window, "trust", "", True)
        == dialog_line(who, window, "other", "", True)
        == today
    )


@pytest.mark.parametrize("pane", [PERMISSION_READ, PERMISSION_BASH])
def test_nothing_from_the_screen_reaches_the_message_but_a_known_title(pane):
    kind, tool = dialogs.dialog_kind(pane)
    said = dialog_line("a (b)", "s:w", kind, tool, False)
    assert "hunter2secret" not in said and "secret-file-name" not in said and "curl" not in said


def test_a_dialog_is_known_again_by_what_it_asks_and_not_by_the_cursor_or_what_stands_above():
    moved = QUESTION.replace("❯ 1. Tonight", "  1. Tonight").replace(
        "  2. At the weekend", "❯ 2. At the weekend"
    )
    same = [QUESTION, moved, "⏺ Something else was said before it.\n" * 3 + QUESTION]
    other = [
        QUESTION.replace("the graph rebuild drill", "the restore drill"),
        QUESTION.replace("At the weekend", "On Monday"),
        PERMISSION_BASH,
        PERMISSION_BASH.replace("example.invalid", "example.test"),
        PERMISSION_READ,
        TRUST_LONG,
    ]
    assert len({dialogs.fingerprint(p) for p in same}) == 1
    assert len({dialogs.fingerprint(p) for p in [QUESTION, *other]}) == 1 + len(other)
    assert "hunter2" not in dialogs.fingerprint(PERMISSION_BASH) and dialogs.fingerprint("")
