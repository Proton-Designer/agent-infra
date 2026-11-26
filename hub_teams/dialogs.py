"""First-run / restart dialogs of Claude Code (v2.1.331), answered unattended (same approach as the Jarvis l6 supervisor).

  * folder trust and bypass-permissions: the cursor starts on "No, exit": Down, Enter
  * "N new MCP servers found": a checklist where Enter TOGGLES the row under the cursor: Space any unticked row, Down to
    "Enable selected", Enter  (launched members use --strict-mcp-config, so this should not appear; handled for safety)
  * development channels warning: the cursor is already on "1. I am using this for local development": Enter
`answer_once` presses at most one dialog's keys and says which; `settle` loops until the main prompt shows.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable

MODE_FOOTERS = ("bypass permissions on", "accept edits on", "shift+tab to cycle", "? for shortcuts")
DIALOG_FOOTER = re.compile(r"Enter to (confirm|select|submit)|Esc to (cancel|dismiss|exit)")


def _option(pane: str, label: str) -> re.Match[str] | None:
    """A menu LINE (not the same words quoted in a transcript above the prompt)."""
    return re.search(
        rf"^[\s│]*(?P<cur>❯)?\s*(\d+\.\s*)?{re.escape(label)}(\s*\(.*\))?[\s│]*$", pane, re.M
    )


def showing_dialog(pane: str) -> bool:
    """Something is waiting for a keypress: a selected menu line and a dialog footer, with no input box mode line."""
    tail = "\n".join([ln for ln in pane.splitlines() if ln.strip()][-20:])
    return (
        not any(f in tail for f in MODE_FOOTERS)
        and "❯" in tail
        and bool(DIALOG_FOOTER.search(tail))
    )


def answer_once(
    pane: str, key: Callable[[str], None], sleep: Callable[[float], None] = time.sleep
) -> str:
    """Return the dialog kind answered ("trust", "mcp", "channels", "resume") or "" when the pane shows none."""
    if not any(f in pane for f in MODE_FOOTERS):
        # an old large session: always the SAME conversation in full, never a summary or a new one
        full, summary = (
            _option(pane, "Resume full session as-is"),
            _option(pane, "Resume from summary (instant, recommended)") or _option(pane, "Resume from summary"),
        )  # fmt: skip
        if full and summary:
            if not full["cur"]:
                key("Down" if summary["cur"] else "Up")
                sleep(0.3)
            key("Enter")
            return "resume"
        keep, new = _option(pane, "Resume"), _option(pane, "Start a new conversation")
        if keep and new:
            if new["cur"]:
                key("Up")
                sleep(0.3)
            key("Enter")
            return "resume"
    if "No, exit" in pane and ("Yes, I trust" in pane or "Yes, I accept" in pane):
        key("Down")
        sleep(0.3)
        key("Enter")
        return "trust"
    if re.search(r"new MCP servers? found", pane) and "Enable selected" in pane:
        for ln in [ln for ln in pane.splitlines() if re.search(r"\[(✔| )\]", ln)]:
            if "[ ]" in ln:
                key("Space")
                sleep(0.2)
            key("Down")
            sleep(0.2)
        key("Enter")
        return "mcp"
    if "I am using this for local development" in pane and "Exit" in pane:
        key("Enter")
        return "channels"
    return ""


def at_prompt(pane: str) -> bool:
    """The main input is showing: the mode footer and the prompt glyph, and no dialog still on screen."""
    return (
        (
            "bypass permissions on" in pane
            or "accept edits on" in pane
            or "shift+tab to cycle" in pane
        )
        and "❯" in pane
        and "No, exit" not in pane
    )


def settle(
    get_pane: Callable[[], str],
    key: Callable[[str], None],
    clock=time.monotonic,
    sleep=time.sleep,
    timeout: float = 90.0,
    poll: float = 1.5,
    on_dialog: Callable[[str], None] | None = None,
) -> bool:
    """Answer every dialog in sequence until the main prompt shows twice in a row. False on timeout."""
    end, clean = clock() + timeout, 0
    while clock() < end:
        p = get_pane()
        kind = answer_once(p, key, sleep)
        if kind:
            clean = 0
            if on_dialog:
                on_dialog(kind)
        else:
            clean = clean + 1 if at_prompt(p) else 0
            if clean >= 2:
                return True
        sleep(poll)
    return False
