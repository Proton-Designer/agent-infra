"""PERMISSION-PROMPTS B: what the shared allow list may hold, how it is installed (a temp config only), and the report."""

from __future__ import annotations

import importlib.util
import inspect
import json
import re
from pathlib import Path

import pytest

from hub.mcp import teams_tools, tools  # noqa: F401 (teams_tools registers its tools)

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location(
    "permission_allowlist", ROOT / "scripts" / "permission_allowlist.py"
)
assert spec and spec.loader
pa = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pa)


@pytest.mark.guard
def test_only_reading_and_everyday_coordination_is_allowed():
    read_only = {n for n, s in tools.REGISTRY.items() if s.read_only}
    assert set(pa.HUB_READ) == read_only
    assert set(pa.HUB_ROUTINE) <= set(tools.REGISTRY) - read_only
    managing = {"spawn_child", "remove", "invite", "leave", "pause_team", "resume_team", "create_room", "create_directive",
                "update_directive", "decide_report", "answer_directive", "post_task", "register_self"}  # fmt: skip
    assert not managing & set(pa.HUB_ROUTINE)
    assert "propose_edit" not in pa.BRAIN_READ
    for name in (
        *pa.HUB_READ,
        *pa.HUB_ROUTINE,
    ):  # nothing listed takes a local file (upload_attachment reads any: never here)
        params = inspect.signature(tools.REGISTRY[name].fn).parameters
        assert not {"path", "file", "file_path", "source"} & set(params), name
    assert "upload_attachment" not in {*pa.HUB_READ, *pa.HUB_ROUTINE}
    for rule in pa.rules():
        assert "*" not in rule and (rule.startswith("mcp__") or rule in pa.SHELL), (
            rule
        )  # nothing takes arguments
        assert not re.search(
            r"Bash\((sh|bash|zsh|python|uv|npm|npx|make|node|curl|wget|ssh|rm|git push|docker|security)\b",
            rule,
        )
        assert not re.search(r"gmail|Drive|Read\(|Write|Edit|WebFetch", rule), rule


def test_install_adds_what_is_missing_and_nothing_else(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    assert "would add" in pa.install(dry_run=True) and not (tmp_path / "cfg").exists()
    pa.install()
    f = tmp_path / "cfg" / "settings.json"
    f.write_text(
        json.dumps({"model": "x", "permissions": {"allow": ["Bash(ls:*)"], "deny": ["Bash(rm:*)"]}})
    )
    f.chmod(0o600)
    pa.install()
    data = json.loads(f.read_text())
    assert data["model"] == "x" and data["permissions"]["deny"] == ["Bash(rm:*)"]
    assert data["permissions"]["allow"][0] == "Bash(ls:*)" and set(pa.rules()) <= set(
        data["permissions"]["allow"]
    )
    assert f.stat().st_mode & 0o777 == 0o600 and pa.install().startswith("ok")
    for body in ("{broken", "[1]", '{"permissions": {"allow": "all"}}'):
        f.write_text(body)
        assert pa.install().startswith("skipped") and f.read_text() == body


def test_report_counts_prompts_before_and_after(tmp_path):
    def turn(mode, name, **given):
        return json.dumps(
            {
                "permissionMode": mode,
                "message": {"content": [{"type": "tool_use", "name": name, "input": given}]},
            }
        )

    d = tmp_path / "-Users-x-proj"
    d.mkdir()
    (d / "a.jsonl").write_text("\n".join([
        turn("default", "mcp__hub__send"), turn("default", "Bash", command="ls -la"), turn("default", "Bash", command="claude --version"),
        turn("default", "Bash", command="claude --version && rm -rf x"), turn("default", "Bash", command="npm run build"),
        turn("bypassPermissions", "Bash", command="npm run build"), turn("default", "Read", file_path="/x"),
    ]))  # fmt: skip
    out = pa.report(projects=tmp_path)
    assert (
        "4 before, 2 with this list" in out
        and "still asks: Bash npm x1" in out
        and "still asks: Bash claude x1" in out
    )
