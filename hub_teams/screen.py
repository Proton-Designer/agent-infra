"""TEAM-WAKE-FROM-START: the ONE judgement of whether a line may be typed into a Claude Code pane. Every tmux ring goes through it:
the team supervisor's doorbell, the kickoff ring and hub-node's tmux wake. Enter on a dialog answers it, and text typed into a
half-written line is sent with it."""

from __future__ import annotations

from hub_teams import dialogs, policies


def blocker(pane: str) -> str:
    """Why typing into this pane is not safe (or useless) now, "" when it is fine. `pane`: the screen with faint text removed."""
    if policies.pane_compacting(pane):
        return "compacting"
    if policies.pane_busy(pane):
        return "busy"
    if dialogs.showing_dialog(pane):
        return "dialog"
    kind = dialogs.blocked_screen(pane)[0]
    if kind:
        return f"{kind}_screen"
    return "" if dialogs.empty_prompt(pane) else "input_not_empty"
