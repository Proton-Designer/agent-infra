"""TEAM-WORKFLOW: the owner-approved working rules are in every team's charter, existing teams get them at the next supervisor start, and
the owner's own words (OWNER-BRIEF.md) are read by every member at session start."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from hub_teams import charter, launcher
from hub_teams.hooks import session_start as hook
from hub_teams.supervisor import TeamSupervisor
from tests.hub_teams.test_spec_charter import spec_for

# one distinctive phrase per rule (and the strict-checks note)
PHRASES = {
    1: "**Test once.**",
    2: "runs only what the author did NOT run",
    3: "one card building and one card testing at a time",
    4: "**No default stops.**",
    10: "never overrides a hard rule",
    5: "means tried for real",
    6: "**OWNER-BRIEF.md**",
    7: "say what it costs and what it has caught",
    8: "**Ship each feature alone, within 30 minutes of passing.**",
    9: "sign-in, money, deletion, privacy",
}


def has_all(text: str) -> list[int]:
    return [n for n, ph in PHRASES.items() if ph not in text]


def test_the_rendered_charter_carries_every_rule(tmp_path):
    spec = spec_for(tmp_path)
    assert has_all(charter.render_team_md(spec)) == []
    assert has_all(charter.managed_block(spec)) == []
    adopted = spec_for(tmp_path)
    assert has_all(charter.render_adopted_md(adopted)) == []
    role = charter.render_role_md(spec, spec.members[1])
    assert "OWNER-BRIEF.md" in role  # re-read after a compaction


def test_owner_brief_is_created_once_and_never_overwritten(tmp_path):
    spec = spec_for(tmp_path)
    charter.write_charter(spec)
    brief = spec.team_dir / "OWNER-BRIEF.md"
    assert brief.read_text().startswith("# OWNER-BRIEF")
    brief.write_text("# OWNER-BRIEF\n2026-12-03 Ayman: 'no default stops'\n")
    charter.write_charter(spec)
    charter.refresh_rules(spec)
    assert "no default stops" in brief.read_text()


def stale_team(tmp_path: Path):
    """A team that exists from before the rules: its TEAM.md and block are the old text."""
    spec = spec_for(tmp_path)
    charter.write_charter(spec)
    team_md = spec.team_dir / "TEAM.md"
    old = team_md.read_text().replace(charter.WORKFLOW_RULES, "(old text)")
    assert old != team_md.read_text()
    team_md.write_text(old)
    (spec.team_dir / "OWNER-BRIEF.md").unlink()
    (spec.team_dir / "directives.json").write_text('["live directive the hub owns"]\n')
    return spec


def test_an_existing_team_is_refreshed_without_touching_the_hubs_live_files(tmp_path):
    spec = stale_team(tmp_path)
    changed = charter.refresh_rules(spec)
    assert "TEAM.md" in changed and "OWNER-BRIEF.md" in changed
    assert has_all((spec.team_dir / "TEAM.md").read_text()) == []
    assert (spec.team_dir / "directives.json").read_text() == '["live directive the hub owns"]\n'
    assert charter.refresh_rules(spec) == []  # idempotent: nothing changed, nothing rewritten


class Rig:
    def __init__(self, spec):
        self.events: list[tuple[str, dict[str, Any]]] = []
        sup: Any = object.__new__(TeamSupervisor)
        sup._bin_fresh = set()
        sup._brain_said = {}
        sup._log = lambda e, k: self.events.append((e, k))
        self.sup = sup
        self.spec = spec


def test_the_supervisor_refreshes_the_rules_once_per_start_even_when_the_bin_cannot_be_refreshed(
    tmp_path, monkeypatch
):
    spec = stale_team(tmp_path)
    rig = Rig(spec)

    def broken(_spec):
        raise PermissionError("read-only bin")

    monkeypatch.setattr(launcher, "install_bin", broken)
    rig.sup.refresh_bin(spec)
    assert has_all((spec.team_dir / "TEAM.md").read_text()) == []
    names = [e for e, _ in rig.events]
    assert "bin_refresh_failed" in names and "charter_refreshed" in names
    (spec.team_dir / "TEAM.md").write_text("(old text again)")
    rig.sup.refresh_bin(spec)  # same process: not again
    assert (spec.team_dir / "TEAM.md").read_text() == "(old text again)"


def test_a_charter_that_cannot_be_written_never_stops_supervision(tmp_path, monkeypatch):
    spec = stale_team(tmp_path)
    rig = Rig(spec)
    monkeypatch.setattr(launcher, "install_bin", lambda s: None)

    def broken(_spec):
        raise PermissionError("read-only")

    monkeypatch.setattr(charter, "refresh_rules", broken)
    rig.sup.refresh_bin(spec)
    assert [k["team"] for e, k in rig.events if e == "charter_refresh_failed"] == [spec.slug]


def test_the_session_start_text_includes_the_owners_words(tmp_path):
    spec = spec_for(tmp_path)
    charter.write_charter(spec)
    d, agent = spec.team_dir, spec.members[1].agent_id
    assert "## OWNER-BRIEF" in hook.build(
        "startup", d, agent, "(none)"
    )  # the file exists from the start
    (d / "OWNER-BRIEF.md").write_text(
        "# OWNER-BRIEF\n2026-12-03 Ayman: 'ship each feature alone'\n"
    )
    text = hook.build("compact", d, agent, "(none)")  # and after a compaction
    assert "## OWNER-BRIEF" in text and "ship each feature alone" in text
    (d / "OWNER-BRIEF.md").unlink()
    assert "## OWNER-BRIEF" not in hook.build(
        "startup", d, agent, "(none)"
    )  # a team without the file: no empty section


def test_a_brief_that_is_not_utf8_leaves_out_that_section_not_the_whole_hook(
    tmp_path, monkeypatch, capsys
):
    spec = spec_for(tmp_path)
    charter.write_charter(spec)
    d, agent = spec.team_dir, spec.members[1].agent_id
    (d / "OWNER-BRIEF.md").write_bytes(b"\xff\xfe not text")
    text = hook.build("startup", d, agent, "(none)")
    assert "## TEAM.md" in text and "## OWNER-BRIEF" not in text and agent in text
    # and main() itself survives any one section blowing up
    monkeypatch.setenv("AGENT_TEAM_DIR", str(d))
    monkeypatch.setenv("AGENT_TEAM_AGENT", agent)
    monkeypatch.setenv("HUB_TOKEN", "")
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO("{}"))
    monkeypatch.setattr(hook, "build", lambda *a: (_ for _ in ()).throw(RuntimeError("boom")))
    assert hook.main() == 0
    out = capsys.readouterr().out
    assert "Grounding could not be fully loaded" in out and "PIPELINE RULE" in out
