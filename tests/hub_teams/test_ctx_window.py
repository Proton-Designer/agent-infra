"""TASK-175: the supervisor's context % is the status line's own `ctx NN%`, else the transcript over the model's REAL window (1M for the
5.x family), else unknown; unknown is reported as unknown and never compacted. (Before: a 200k assumption showed 147%.)"""

from __future__ import annotations

import json
from pathlib import Path

from hub_teams import policies
from hub_teams.registry import Registry
from hub_teams.secrets import FakeStore
from hub_teams.spec import parse_spec
from hub_teams.supervisor import CHECKPOINT, TeamSupervisor
from tests.hub_teams.fakes import FakeHub, RecTmux

STATUS = "  me | Sonnet 5.5 | ctx {n}% | 5h 38%\n"


def write(dirp: Path, sid: str, model: str, tokens: int) -> None:
    dirp.mkdir(parents=True, exist_ok=True)
    line = {
        "type": "assistant",
        "message": {
            "model": model,
            "usage": {"input_tokens": 5, "cache_read_input_tokens": tokens},
        },
    }
    (dirp / f"{sid}.jsonl").write_text(json.dumps(line) + "\n")


def test_window_known_for_the_5x_family_unknown_otherwise(monkeypatch):
    monkeypatch.delenv("TEAM_CTX_WINDOW", raising=False)
    for m in ("claude-sonnet-5-5", "claude-opus-5-5", "claude-fable-5-2", "claude-sonnet-4-5[1m]"):
        assert policies.window_for(m) == 1_000_000, m
    assert policies.window_for("claude-haiku-3") is None and policies.window_for("") is None
    monkeypatch.setenv("TEAM_CTX_WINDOW", "500000")
    assert policies.window_for("whatever") == 500_000


def test_transcript_pct_uses_the_real_window_and_unknown_is_none(tmp_path, monkeypatch):
    monkeypatch.delenv("TEAM_CTX_WINDOW", raising=False)
    write(tmp_path, "a", "claude-sonnet-5-5", 147_000)
    assert (
        policies.context_pct(tmp_path / "a.jsonl") == 14.7
    )  # was 73.5%: and 147% for a 300k context under the old assumption
    write(tmp_path, "b", "mystery-model", 147_000)
    assert policies.context_pct(tmp_path / "b.jsonl") is None
    (tmp_path / "c.jsonl").write_text("")
    assert policies.context_pct(tmp_path / "c.jsonl") is None
    assert (
        policies.statusline_pct("x\n" + STATUS.format(n=41)) == 41.0
        and policies.statusline_pct("no status here") is None
    )


class Rig:
    def __init__(self, tmp: Path) -> None:
        self.home = tmp / "dev" / "proj"
        self.home.mkdir(parents=True)
        self.tmux = RecTmux()
        self.tmux.session = "team-tctx"
        self.tmux.win = {"lead-0": "❯ \n", "engineer-1": "❯ \n"}
        self.hub, self.reg = FakeHub(), Registry(tmp / "state", roots=(tmp,))
        self.projects = tmp / "projects" / "p"
        from hub_teams import launcher

        la = launcher.TeamLauncher(
            self.tmux,  # type: ignore[arg-type]
            "http://x",
            Path(__file__).resolve().parents[2],
            "claude",
            token_cmd="echo t",
        )
        from hub_teams.provision import Provisioner

        prov = Provisioner(self.hub, FakeStore(), la, self.reg, "http://x", roots=(tmp,))
        self.now = 2_000_000.0
        self.sup = TeamSupervisor(
            "mini",
            self.hub,
            self.reg,
            la,
            prov,
            self.tmux,  # type: ignore[arg-type]
            tmp / "u.json",
            tmp / "projects",
            (tmp,),
            clock=lambda: self.now,
        )  # type: ignore[arg-type]
        spec = parse_spec(
            {
                "run_id": "R", "slug": "tctx", "name": "T", "host": "mini", "home_dir": str(self.home),
                "members": [
                    {"agent_id": "tctx-lead-1", "role_key": "lead", "model": "sonnet", "parent": None},
                    {"agent_id": "tctx-engineer-1", "role_key": "engineer", "model": "sonnet", "parent": "tctx-lead-1", "position": 1},
                ],
            },
            (tmp,),
        )  # fmt: skip
        self.spec = spec
        self.reg.save(spec, "running")

    def tick(self) -> None:
        self.now += 100
        self.sup.tick()

    def typed(self) -> list[str]:
        return [m[3] for m in self.tmux.mutations if m[0] == "type"]


def test_unknown_context_is_reported_unknown_and_never_compacted(tmp_path):
    r = Rig(tmp_path)  # no status line in the panes, no transcript
    r.tick()
    assert r.typed() == []
    assert all(m["ctx_pct"] is None for m in r.hub.states[-1][2])


def test_a_1m_transcript_at_147k_is_not_compacted_but_the_status_line_at_60_percent_is(tmp_path):
    r = Rig(tmp_path)
    lead = r.spec.members[0]
    write(
        r.projects, lead.session_id, "claude-sonnet-5-5", 147_000
    )  # 14.7% of 1M (the old code said 73%: compact)
    import hub_teams.launcher as lm

    r.sup.projects_dir = r.projects.parent
    assert lm.transcript_for(lead.session_id, r.projects.parent) is not None
    r.tick()
    assert (
        r.typed() == []
        and {m["agent_id"]: m["ctx_pct"] for m in r.hub.states[-1][2]}[lead.agent_id] == 15
    )
    r.tmux.win["lead-0"] = "❯ \n" + STATUS.format(
        n=60
    )  # the status line wins and is over the 55% line: checkpoint first
    r.tick()
    assert len(r.typed()) == 1 and r.typed()[0].startswith(CHECKPOINT[:20])
    assert r.hub.states[-1][2][0]["ctx_pct"] == 60
