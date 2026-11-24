"""TASK-168: managed compaction for the librarian: threshold, idle only, checkpoint before /compact, resume prompt, cooldown, off."""

from __future__ import annotations

import json
from pathlib import Path

from hub_teams import librarian_compact as lc


class FakeTmux:
    def __init__(self) -> None:
        self.alive = True
        self.pane_text = "❯ \n"
        self.typed: list[str] = []

    def has_session(self, session: str) -> bool:
        return self.alive

    def session_pane(self, session: str, lines: int = 60) -> str:
        return self.pane_text

    def session_type(self, session: str, text: str) -> None:
        self.typed.append(text)


IDLE = "some output\n❯ \n"
BUSY = "working\n✢ Reading… (3m 4s · esc to interrupt)\n"
COMPACTING = "✻ Compacting conversation… \n"


def write_transcript(projects: Path, folder: Path, tokens: int) -> None:
    enc = "".join(c if c.isalnum() else "-" for c in str(folder))
    d = projects / enc
    d.mkdir(parents=True, exist_ok=True)
    line = {
        "type": "assistant",
        "message": {
            "model": "claude-sonnet-5-5",
            "usage": {"input_tokens": 10, "cache_read_input_tokens": tokens},
        },
    }
    (d / "s1.jsonl").write_text(json.dumps(line) + "\n")


class Rig:
    def __init__(self, tmp_path: Path, pct: float = 60.0, threshold: float = 55) -> None:
        self.folder, self.projects = tmp_path / "lib", tmp_path / "projects"
        self.folder.mkdir()
        self.t = FakeTmux()
        self.clock = 10_000.0
        self.c = lc.Compactor(
            tmux=self.t,  # type: ignore[arg-type]
            session="librarian",
            folder=self.folder,
            projects_dir=self.projects,
            threshold=threshold,
            now=lambda: self.clock,
        )
        self.set_pct(pct)

    def set_pct(self, pct: float) -> None:
        write_transcript(self.projects, self.folder, int(pct / 100 * 1_000_000) - 10)

    def step(self, advance: float = 60) -> str:
        self.clock += advance
        return self.c.step()


def test_the_statusline_ctx_percent_wins_over_the_transcript_estimate(tmp_path):
    r = Rig(
        tmp_path, pct=63
    )  # the transcript says 63 % of 200k, the statusline knows the window is 1M
    r.t.pane_text = "x\n  aymanmohammed ~/lib | Sonnet 5.5 | ctx 13% | 5h 38%\n"
    assert "below" in r.step() and r.t.typed == []
    r.t.pane_text = "x\n  me | Sonnet 5.5 | ctx 57% | 5h 38%\n"
    r.step()
    assert r.t.typed and r.t.typed[0].startswith("CONTEXT CHECKPOINT")


def test_below_threshold_does_nothing(tmp_path):
    r = Rig(tmp_path, pct=50)
    assert "below" in r.step() and r.t.typed == []


def test_at_threshold_when_idle_asks_for_the_state_note_first_then_compacts_then_resumes(tmp_path):
    r = Rig(tmp_path, pct=60)
    r.t.pane_text = IDLE
    r.step()
    assert (
        len(r.t.typed) == 1
        and r.t.typed[0].startswith("CONTEXT CHECKPOINT")
        and "state note" in r.t.typed[0]
    )
    assert not any(
        x.startswith("/compact") for x in r.t.typed
    )  # never /compact before the checkpoint turn ended
    r.t.pane_text = BUSY  # it is writing the note
    assert "waiting" in r.step(30) and len(r.t.typed) == 1
    r.t.pane_text = IDLE  # the note turn ended
    r.step(30)
    assert r.t.typed[1].startswith("/compact keep:")
    r.t.pane_text = COMPACTING
    assert r.step(20) == "compacting" and len(r.t.typed) == 2
    r.t.pane_text = IDLE
    r.set_pct(8)
    assert "compacted" in r.step(60)
    assert (
        r.t.typed[2].startswith("You were just compacted")
        and "CLAUDE.md" in r.t.typed[2]
        and "state note" in r.t.typed[2]
    )
    assert "nudged" not in r.t.typed[2] or "without waiting" in r.t.typed[2]
    r.step(30)
    r.step(130)
    assert json.loads((r.folder / ".compaction.json").read_text()).get("phase") is None


def test_never_starts_mid_turn(tmp_path):
    r = Rig(tmp_path, pct=80)
    r.t.pane_text = BUSY
    assert "mid-turn" in r.step() and r.t.typed == []
    r.t.pane_text = COMPACTING
    r.step()
    assert r.t.typed == []
    r.t.pane_text = IDLE
    r.step()
    assert len(r.t.typed) == 1  # the next idle moment


def test_cooldown_after_a_compaction_and_a_checkpoint_that_never_ends_is_abandoned_not_forced(
    tmp_path,
):
    r = Rig(tmp_path, pct=60)
    r.t.pane_text = IDLE
    r.step()
    r.t.pane_text = BUSY  # the checkpoint turn never ends
    r.step(lc.CHECKPOINT_WAIT_S + 5)
    assert not any(
        x.startswith("/compact") for x in r.t.typed
    )  # no compaction without a finished checkpoint
    r.t.pane_text = IDLE
    assert "recently" in r.step(60)  # cooldown before the retry
    assert len(r.t.typed) == 1
    r.step(lc.COOLDOWN_S + 5)
    assert len(r.t.typed) == 2 and r.t.typed[1].startswith("CONTEXT CHECKPOINT")


def test_off_not_running_and_state_reset_when_the_session_goes_away(tmp_path):
    r = Rig(tmp_path, pct=90, threshold=0)
    r.t.pane_text = IDLE
    assert r.step() == "off" and r.t.typed == []
    r.c.threshold = 55
    r.step()
    assert (r.folder / ".compaction.json").exists() and json.loads(
        (r.folder / ".compaction.json").read_text()
    )["phase"] == "checkpoint"
    r.t.alive = False  # the daily fresh restart killed it mid-checkpoint
    assert r.step() == "not running"
    assert "phase" not in json.loads((r.folder / ".compaction.json").read_text())


def test_context_window_override_and_env_threshold(tmp_path, monkeypatch):
    monkeypatch.setenv("LIBRARIAN_CTX_WINDOW", "5000000")
    r = Rig(tmp_path, pct=60)
    assert r.c.pct() < 15  # 600k tokens of a 5M window (a 1M window would say 60)
    monkeypatch.setenv("LIBRARIAN_COMPACT_PCT", "10")
    monkeypatch.setenv("LIBRARIAN_DIR", str(tmp_path / "x"))
    assert lc.from_env().threshold == 10
    monkeypatch.setenv("LIBRARIAN_COMPACT_PCT", "junk")
    assert lc.from_env().threshold == lc.DEFAULT_PCT
