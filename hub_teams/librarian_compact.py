"""Managed compaction for the Brain librarian (TASK-168). The same rule as the agent teams (hub_teams.policies): at >= 55 % context, at the
next IDLE moment (never mid-turn), the session is told to write its state note, then it is compacted, then it is told to re-read CLAUDE.md and
the state note and carry on. Claude Code's own idle compaction is switched off in the librarian's settings, so this is the only compaction.

One small state machine, one step per call (`librarian.sh ensure` calls `python -m hub_teams.librarian_compact` every minute), state in
`<librarian dir>/.compaction.json`. Nothing blocks. Context % is read from the transcript like the team supervisor does."""

from __future__ import annotations

import json
import os
import re
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from hub_teams import policies
from hub_teams.tmuxio import Tmux

DEFAULT_PCT = 55
COOLDOWN_S = 900  # never twice within 15 minutes
CHECKPOINT_WAIT_S = 20 * 60  # the state note write may take a while (Drive calls)
COMPACT_WAIT_S = 25 * 60
CTX_RE = re.compile(r"ctx (\d{1,3})%")
MIN_TURN_S = 8  # after typing a prompt the pane needs a moment to show it is busy

CHECKPOINT = (
    "CONTEXT CHECKPOINT (managed compaction at {pct:.0f}%): write your complete current state to your Drive state note now "
    "(what you were doing, the batch position and the ids done so far, the exact next step, open questions), then end your "
    "turn. Do not start anything else."
)
COMPACT = "/compact keep: the librarian role and rules in CLAUDE.md, where the state note is, the batch you are in and the exact next step"
RESUME = (
    "You were just compacted. Re-read CLAUDE.md in this folder and your Drive state note in full, then continue exactly where "
    "you left off, without waiting to be nudged. Check read_inbox for anything that arrived meanwhile; set_status honestly."
)


def newest_transcript(projects_dir: Path, folder: Path) -> Path | None:
    enc = "".join(c if c.isalnum() else "-" for c in str(folder))
    hits = sorted((projects_dir / enc).glob("*.jsonl"), key=lambda p: p.stat().st_mtime)
    return hits[-1] if hits else None


def window(model: str) -> int | None:
    env = os.environ.get("LIBRARIAN_CTX_WINDOW")
    return int(env) if env and env.isdigit() else policies.window_for(model)


class Compactor:
    def __init__(
        self,
        *,
        tmux: Tmux,
        session: str,
        folder: Path,
        projects_dir: Path,
        threshold: float = DEFAULT_PCT,
        now: Callable[[], float] = time.time,
    ) -> None:
        self.t, self.session, self.folder, self.projects_dir = tmux, session, folder, projects_dir
        self.threshold, self.now = threshold, now
        self.path = folder / ".compaction.json"

    # state ------------------------------------------------------------------------------
    def _load(self) -> dict[str, Any]:
        try:
            d = json.loads(self.path.read_text())
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self, st: dict[str, Any]) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(st))
        tmp.replace(self.path)

    # facts ------------------------------------------------------------------------------
    def pct(self, pane: str = "") -> float:
        """The statusline's own `ctx NN%` when the pane shows it (authoritative: it knows the real window, 1M for Sonnet 5.5), else the
        transcript over LIBRARIAN_CTX_WINDOW / the default window."""
        m = CTX_RE.findall(pane)
        if m:
            return float(m[-1])
        tr = newest_transcript(self.projects_dir, self.folder)
        if tr is None:
            return 0.0
        tokens, model = policies.context_tokens(tr)
        win = window(model)
        return (
            round(100.0 * tokens / win, 1) if win else 0.0
        )  # unknown window: 0, never a guess that compacts

    def _pane(self) -> str:
        return self.t.session_pane(self.session, 40)

    # the one step ------------------------------------------------------------------------
    def step(self) -> str:
        """Advance by at most one action. Returns a short log line (what happened or why nothing did)."""
        if self.threshold <= 0:
            return "off"
        st = self._load()
        now = self.now()
        if not self.t.has_session(self.session):
            if st.get("phase"):
                self._save({"last": st.get("last", 0)})
            return "not running"
        pane = self._pane()
        busy, compacting = policies.pane_busy(pane), policies.pane_compacting(pane)
        pct = self.pct(pane)
        phase = st.get("phase")

        if not phase:
            if pct < self.threshold:
                return f"{pct:.0f}% below {self.threshold:.0f}%"
            if now - float(st.get("last", 0)) < COOLDOWN_S:
                return "compacted recently"
            if busy:
                return f"{pct:.0f}% >= {self.threshold:.0f}%, mid-turn: waiting for it to go idle"
            if why := self.t.session_type(self.session, CHECKPOINT.format(pct=pct)):
                return f"state note not asked ({why}): will retry"
            self._save({"phase": "checkpoint", "since": now, "pct": pct, "last": st.get("last", 0)})
            return f"{pct:.0f}% >= {self.threshold:.0f}%: asked for the state note"

        if phase == "checkpoint":
            if now - st["since"] < MIN_TURN_S or busy:
                if (
                    now - st["since"] > CHECKPOINT_WAIT_S
                ):  # never compact without a finished checkpoint turn
                    self._save({"last": now})
                    return "checkpoint turn never finished: gave up, will retry after the cooldown"
                return "waiting for the state note turn to end"
            if why := self.t.session_type(self.session, COMPACT):
                return f"/compact not typed ({why}): will retry"
            self._save({**st, "phase": "compacting", "at": now})
            return "state note turn ended: sent /compact"

        if phase == "compacting":
            before = float(st.get("pct", 0))
            done = pct <= max(before - 15, 5) or (
                not busy and not compacting and now - st["at"] > 30 and pct < before * 0.6
            )
            if done and not busy and not compacting:
                if why := self.t.session_type(self.session, RESUME):
                    return f"resume line not typed ({why}): will retry"
                self._save({"phase": "resuming", "at": now, "last": now, "pct": before})
                return f"compacted {before:.0f}% -> {pct:.0f}%: told it to re-read CLAUDE.md and the state note"
            if now - st["at"] > COMPACT_WAIT_S:
                self._save({"last": now})
                return "compaction not confirmed after 25 min: reset"
            return "compacting"

        if phase == "resuming":
            if now - st["at"] > 120 or busy:
                self._save({"last": st.get("last", now)})
            return "resumed"
        self._save({"last": st.get("last", 0)})
        return "reset unknown phase"


def from_env() -> Compactor:
    folder = Path(os.environ.get("LIBRARIAN_DIR") or "~/.agent-infra/librarian").expanduser()
    projects = Path(
        os.environ.get("CLAUDE_PROJECTS_DIR") or Path.home() / ".claude" / "projects"
    ).expanduser()
    raw = os.environ.get("LIBRARIAN_COMPACT_PCT", str(DEFAULT_PCT))
    try:
        threshold = float(raw)
    except ValueError:
        threshold = float(DEFAULT_PCT)
    return Compactor(
        tmux=Tmux(os.environ.get("TMUX_BIN") or "tmux"),
        session=os.environ.get("LIBRARIAN_SESSION") or "librarian",
        folder=folder,
        projects_dir=projects,
        threshold=threshold,
    )


def main() -> int:
    try:
        print("librarian-compact:", from_env().step())
    except Exception as e:  # the watchdog must never fail because of this
        print(f"librarian-compact: error {type(e).__name__}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
