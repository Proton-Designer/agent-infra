"""TEAM-ACCOUNT: a team runs on the Claude account chosen for it: its config folder, its trust, its usage, its window."""

import json
import os
import subprocess
import time
from dataclasses import replace
from pathlib import Path

import pytest

from hub_teams import accounts, launcher, supervisor, trust, window
from hub_teams.spec import SpecError, parse_spec, spec_dict_from_hub, spec_to_dict
from tests.hub_teams.fakes import hub_payload

B = {"claude_account": "claude-b"}


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


def sign_in(home: Path, label="claude-b"):
    d = home / f".{label}"
    d.mkdir(exist_ok=True)
    (d / ".claude.json").write_text(json.dumps({"oauthAccount": {"x": 1}}))
    return d


def spec_of(home: Path, policies=None):
    (home / "proj").mkdir(exist_ok=True)
    return parse_spec(
        spec_dict_from_hub(hub_payload("acct-team", str(home / "proj"), policies=policies)), (home,)
    )


def env_of(script: str, before: str = "") -> str:
    """What CLAUDE_CONFIG_DIR is once the script's own account line ran."""
    lines = [x for x in script.splitlines() if "CLAUDE_CONFIG_DIR" in x and "SESS=" not in x]
    env = {**os.environ, "CLAUDE_CONFIG_DIR": before}
    r = subprocess.run(
        ["bash", "-c", "\n".join([*lines, 'printf %s "${CLAUDE_CONFIG_DIR-unset}"'])],
        capture_output=True, text=True, env=env,
    )  # fmt: skip
    return r.stdout


def test_the_launch_script_names_the_account_and_the_first_one_stays_unset(home):
    first, second = spec_of(home), spec_of(home, B)
    sh = lambda s: launcher.render_launch_sh(s, s.lead, "http://h")  # noqa: E731
    assert env_of(sh(first), before="/somebody/else") == "unset"
    assert env_of(sh(second)) == str(home / ".claude-b")
    # set before the transcript is looked for, or a restart would begin a blank conversation
    assert sh(second).index("export CLAUDE_CONFIG_DIR") < sh(second).index("SESS=(--resume")


def test_the_account_survives_the_registry_and_an_old_team_is_on_the_first(home):
    s = spec_of(home, B)
    assert parse_spec(spec_to_dict(s), (home,)).policies.claude_account == "claude-b"
    old = spec_to_dict(s)
    del old["policies"]["claude_account"]
    assert parse_spec(old, (home,)).policies.claude_account == "main"


@pytest.mark.parametrize("bad", ["../x", "/etc", "a b", "A", "x;y", "-b"])
def test_only_a_label_is_taken_never_a_path(home, bad):
    with pytest.raises(SpecError):
        spec_of(home, {"claude_account": bad})
    with pytest.raises(ValueError):
        accounts.team_folder(bad)


def test_an_account_that_is_not_signed_in_is_said_before_anything_starts(home):
    class Never:
        def __getattr__(self, name):
            raise AssertionError(f"tmux {name} was called")

    la = launcher.TeamLauncher(Never(), "http://h")  # type: ignore[arg-type]
    for state in (None, "{", "[]", "{}"):
        if state is not None:
            (home / ".claude-b").mkdir(exist_ok=True)
            (home / ".claude-b" / ".claude.json").write_text(state)
        with pytest.raises(SpecError, match="not signed in"):
            la.launch(spec_of(home, B))
    sign_in(home)
    assert accounts.not_ready("claude-b") == "" and accounts.not_ready("main") == ""


def test_the_folder_is_trusted_in_the_accounts_own_config(home, monkeypatch):
    d, seen = sign_in(home), []
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)  # HOME is a scratch folder here
    monkeypatch.delenv("TEAM_CLAUDE_CONFIG", raising=False)
    monkeypatch.setattr(trust, "ensure_trusted", lambda h, c=None: seen.append(c))  # None = busy
    la = launcher.TeamLauncher(None, "http://h", Path("/r"))  # type: ignore[arg-type]
    s = spec_of(home, B)
    assert la.start_member(s, s.lead) is False
    assert seen == [d / ".claude.json"]


def test_a_transcript_is_found_in_either_account_and_the_newest_wins(home, monkeypatch):
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    a, b = (home / f / "projects" / "p" / "S1.jsonl" for f in (".claude", ".claude-b"))
    for f, age in ((a, 100), (b, 0)):
        f.parent.mkdir(parents=True)
        f.write_text("{}")
        os.utime(f, (time.time() - age, time.time() - age))
    assert launcher.transcript_for("S1") == b
    b.unlink()
    assert launcher.transcript_for("S1") == a


def test_usage_is_read_and_reported_for_the_teams_own_account(home):
    d = sign_in(home)
    sup = object.__new__(supervisor.TeamSupervisor)
    sup.usage_file = home / "usage-state.json"
    for f, pct in ((sup.usage_file, 97), (d / "usage-state.json", 12)):
        f.write_text(
            json.dumps(
                {
                    "captured_at": time.time(),
                    "rate_limits": {"five_hour": {"used_percentage": pct, "resets_at": 1}},
                }
            )
        )
    first, second = sup._usage_reading(spec_of(home)), sup._usage_reading(spec_of(home, B))
    assert first and first["five_hour_pct"] == 97 and "account" not in first
    assert second and second["five_hour_pct"] == 12 and second["account"] == "claude-b"


def test_ghostty_for_the_first_account_terminal_for_the_second(home, monkeypatch):
    ran: list[list[str]] = []
    monkeypatch.setattr(window, "_run", lambda a: ran.append(a) or True)
    monkeypatch.setattr(window, "watched", lambda *a: False)
    monkeypatch.setattr(window.shutil, "which", lambda n: "/opt/tm ux")
    first, second = spec_of(home), spec_of(home, B)
    (second.team_dir / "bin").mkdir(parents=True)
    window.show(first)
    window.show(second)
    assert "Ghostty.app" in ran[0] and ran[0][-1] == "=team-acct-team"
    assert "-g" not in ran[0]  # Ghostty opened behind other apps shows no window
    assert ran[1][:4] == ["/usr/bin/open", "-g", "-a", "Terminal"]
    f = Path(ran[1][4])
    assert os.access(f, os.X_OK)
    assert "'/opt/tm ux' attach -t =team-acct-team" in f.read_text()
    # already on his screen: no second window
    monkeypatch.setattr(window, "watched", lambda *a: True)
    window.show(first)
    assert len(ran) == 2


def test_no_ghostty_falls_back_to_terminal_and_a_failure_never_raises(home, monkeypatch):
    ran: list[list[str]] = []
    monkeypatch.setattr(window, "_run", lambda a: ran.append(a) or False)
    monkeypatch.setattr(window, "watched", lambda *a: False)
    monkeypatch.setattr(window.shutil, "which", lambda n: "/bin/tmux")
    s = spec_of(home)
    window.show(s)  # the team's bin folder is missing: said in the log only
    (s.team_dir / "bin").mkdir(parents=True)
    window.show(s)
    assert any("Terminal" in a for a in ran[-1])


def test_a_launcher_opens_windows_only_where_the_host_asked_for_it(home):
    la, shown = launcher.TeamLauncher(None, "http://h", Path("/r")), []  # type: ignore[arg-type]
    la.show_team(spec_of(home))  # the default: tests and other callers open nothing
    la.show = shown.append
    la.show_team(spec_of(home))
    assert len(shown) == 1


def test_a_start_on_a_signed_out_account_leaves_the_team_stopped(home):
    sup = object.__new__(supervisor.TeamSupervisor)
    with pytest.raises(SpecError, match="not signed in"):
        sup.start_team(spec_of(home, B))  # nothing of `sup` was touched: it has no registry


def test_a_member_gets_the_status_line_of_its_own_account(home):
    """A member loads no user settings: without this it has no status line, and nothing saves its plan figures."""
    first, second = spec_of(home), spec_of(home, B)
    lines: dict[str, dict] = {"claude": {"type": "command", "command": "bash one"}}
    lines["claude-b"] = {"type": "command", "command": "bash two", "padding": 0}
    for folder, line in lines.items():
        (home / f".{folder}").mkdir()
        (home / f".{folder}" / "settings.json").write_text(json.dumps({"statusLine": line}))

    def written(spec, m):
        md = launcher.write_member_files(spec, m, "http://h").parent
        return json.loads((md / "settings.json").read_text()).get("statusLine")

    assert written(first, first.lead) == lines["claude"]
    assert written(second, second.lead) == lines["claude-b"]
    # an adopted team's own member keeps the profile it had, which is not known here
    watched = replace(second, mode="adopted")
    theirs = replace(watched.lead, managed=False)
    assert launcher.account_status_line(watched, theirs) is None


@pytest.mark.parametrize(
    "text",
    [None, "not json", "[]", "{}", '{"statusLine": "bash x"}', '{"statusLine": {"type": "x"}}'],
)
def test_no_status_line_is_made_up_for_an_account_without_one(home, text):
    spec = spec_of(home, B)
    (home / ".claude-b").mkdir()
    if text is not None:
        (home / ".claude-b" / "settings.json").write_text(text)
    assert launcher.account_status_line(spec, spec.lead) is None
    assert "statusLine" not in launcher.render_settings(spec, spec.lead)
