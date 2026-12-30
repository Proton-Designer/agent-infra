"""AGENT-HOMES: what scripts/librarian.sh does around a start, and how a session stuck at a first-run question is seen.

  python -m hub_teams.agent_homes trust SERVICE HOME CONFIG   exit 0 = done or not covered; 3 = the config is busy, try again
  python -m hub_teams.agent_homes look HOME                   the pane on stdin; prints the question it is stopped at, if any

Nothing here presses a key or answers a question."""

from __future__ import annotations

import re
import sys
from pathlib import Path

from hub_teams import accounts, dialogs, trust

STUCK = ".startup-question"  # in the service's home; the hub lists it while it is there
# the last line of the real dialogs: "Enter to confirm ..." (most), "Space to select ..." (new MCP servers), "Esc to dismiss" (an old
# conversation). Not "Enter to select" (a question of the model's) and not a permission box's "Esc to cancel · Tab to amend"
HINT = re.compile(r"enter to confirm|^space to select\b|^esc to dismiss$")
# words on the screen -> what the question is. Only Claude Code's own first-run dialogs
QUESTIONS = (
    ("Yes, I trust this folder", "folder trust"),
    ("Yes, I accept", "bypass permissions"),
    ("Claude in Chrome extension detected", "Claude in Chrome"),
    ("new MCP server", "new MCP servers"),
    ("Loading development channels", "development channels"),
)


def startup_question(pane: str) -> str:
    """ "" unless the pane ENDS in a first-run dialog's key hint (a transcript that quotes one has the input box below). Case is not
    compared: Claude Code 2.1.358 writes the Chrome one in lower case."""
    lines = [x.lower() for x in dialogs._lines(pane)]
    end = lines[-6:]  # a narrow pane wraps the hint over several lines
    # the input box: the prompt closed by its lower rule, or the mode footer (a dialog may have a rule at its top)
    box = any(a.startswith("❯") and b.startswith("─") for a, b in zip(end, end[1:], strict=False))
    if box or any(f in x for x in end for f in dialogs.MODE_FOOTERS):
        return ""
    if not any(HINT.search(" ".join(end[i:])) for i in range(len(end))):
        return ""
    above = " ".join(lines[-dialogs.KIND_LOOK_BACK :])
    return next((name for words, name in QUESTIONS if words.lower() in above), "not one we know")


def stopped_at(home: Path | str) -> str:
    try:
        return (Path(home).expanduser() / STUCK).read_text().strip()[:40]
    except (OSError, ValueError):
        return ""


def main(argv: list[str]) -> int:
    if len(argv) == 4 and argv[0] == "trust":
        service, home, config = argv[1], Path(argv[2]), Path(argv[3])
        if not accounts.covers(service, home):
            return 0
        return 3 if trust.ensure_trusted(home, config) is None else 0
    if len(argv) == 2 and argv[0] == "look":
        home = Path(argv[1])
        found = startup_question(sys.stdin.read())
        if found:
            (home / STUCK).write_text(found + "\n")
            print(found)
        else:
            (home / STUCK).unlink(missing_ok=True)
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
