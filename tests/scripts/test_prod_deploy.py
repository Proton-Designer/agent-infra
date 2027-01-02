"""`scripts/prod.sh deploy` (TASK-176): production runs from its own detached worktree, changed only by `deploy`; services are switched one at a
time with a health check each; a failed check rolls back to the previous sha. Fakes only: launchctl, uv (sync/backup/check are recorded, ops
render/ports/url run the REAL ops of the checkout being deployed), curl (unhealthy while the deploy dir sits on the sha in the file `bad_sha`),
and a throwaway git repo that holds a copy of scripts/, ops/ and integrations/."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from ops import hold
from tests.scripts import fake_launchctl

ROOT = Path(__file__).resolve().parents[2]
NO_LIVE = ROOT / "tests" / "no_live"  # `ops status` asks the services on their real ports
SERVICES = ("hub", "brain-mcp", "brain-indexer")


def git(repo: Path, *a: str) -> str:
    env = {
        **os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
    }  # fmt: skip
    return subprocess.run(
        ["git", "-C", str(repo), *a], capture_output=True, text=True, check=True, env=env
    ).stdout.strip()


class Rig:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.src = tmp / "dev" / "agent-infra"  # the "main" checkout prod used to run from
        for d in ("scripts", "ops", "integrations"):
            shutil.copytree(
                ROOT / d, self.src / d, ignore=shutil.ignore_patterns("__pycache__", "*.pyc")
            )
        (self.src / "hub" / "db" / "migrations").mkdir(parents=True)
        (self.src / "hub" / "db" / "migrations" / "001_a.sql").write_text("-- a\n")
        (self.src / ".gitignore").write_text("__pycache__/\n.venv/\n")  # as the real repo
        git(self.src, "init", "-q", "-b", "main")
        git(self.src, "add", "-A")
        git(self.src, "commit", "-q", "-m", "A")
        self.a = git(self.src, "rev-parse", "HEAD")
        (self.src / "hub" / "db" / "migrations" / "002_b.sql").write_text("-- b\n")
        git(self.src, "add", "-A")
        git(self.src, "commit", "-q", "-m", "B")
        self.b = git(self.src, "rev-parse", "HEAD")
        self.bin, self.agents, self.data = (
            tmp / "bin",
            tmp / "LaunchAgents",
            tmp / "data dir",
        )  # a space, like Application Support
        self.deploy = self.data / "deploy"
        for d in (self.bin, self.agents, tmp / "logs", tmp / "home"):
            d.mkdir(parents=True, exist_ok=True)
        (tmp / "logs").chmod(0o700)
        self.state, self.log = tmp / "lcstate", tmp / "lclog"
        fake_launchctl.install(self.bin / "launchctl", self.state, self.log)
        (self.state / "loaded").mkdir(parents=True, exist_ok=True)
        (self.bin / "uv").write_text(
            "#!/bin/bash\n"
            f'echo "$PWD :: $*" >> "{tmp}/uvlog"\n'
            'args=("$@"); i=0\n'
            'for a in "${args[@]}"; do [ "$a" = ops ] && break; i=$((i+1)); done\n'
            '[ "$i" = "${#args[@]}" ] && exit 0\n'  # uv sync: nothing to do
            'rest=("${args[@]:$((i+1))}")\n'
            f'[ "${{rest[0]}}" = check ] && exit 0\n'
            f'[ "${{rest[0]}}" = backup ] && {{ [ -f "{tmp}/backup_fails" ] && exit 1; echo "$PWD" >> "{tmp}/backups"; exit 0; }}\n'
            f'PYTHONPATH="{NO_LIVE}:$PWD" exec {sys.executable} -m ops "${{rest[@]}}"\n'
        )
        (self.bin / "probe").write_text("#!/bin/sh\nexit 1\n")  # every port is free
        (self.bin / "pgrep").write_text("#!/bin/sh\nexit 1\n")
        (self.bin / "curl").write_text(
            f'#!/bin/sh\necho "$(git -C "{self.deploy}" rev-parse HEAD 2>/dev/null) $*" >> "{tmp}/curled"\n'
            f'at="$(git -C "{self.deploy}" rev-parse HEAD 2>/dev/null)"\n'
            f'[ -f "{tmp}/all_bad" ] && exit 22\n'
            # the Brain's indexer is red on one sha: /healthz answers 503 with a body
            f'case "$*" in *8711*) if [ -f "{tmp}/indexer_body" ] && [ "$at" = "$(cat "{tmp}/indexer_sha")" ]; then\n'
            f'  case " $* " in *" -fsS "*) exit 22 ;; esac; cat "{tmp}/indexer_body"; exit 0; fi ;; esac\n'
            f'case "$*" in *readyz*) if [ -f "{tmp}/watched" ] && [ "$at" = "$(cat "{tmp}/watched")" ]; then\n'
            f'  [ -f "{tmp}/dies" ] && echo \'{{"pid": 999}}\' > "{self.data}/hub/hub.db.owner"\n'
            f'  [ -f "{tmp}/kill_in_soak" ] && {{ rm "{tmp}/kill_in_soak"; . "{tmp}/killgroup"; }}\n'
            f'  [ -f "{tmp}/loop_ended" ] && {{ echo \'{{"late":[{{"part":"rules","ended":true}},{{"part":"mail bridge","ended":true}}]}}\'; exit 0; }}; fi\n'
            f'  [ -f "{tmp}/bridge_down" ] && {{ echo \'{{"late":[{{"part":"mail bridge","ended":true}}]}}\'; exit 0; }}\n'
            f"  echo '{{\"late\":[]}}'; exit 0 ;; esac\n"
            f'[ -f "{tmp}/bad_sha" ] && [ "$(git -C "{self.deploy}" rev-parse HEAD)" = "$(cat "{tmp}/bad_sha")" ] \\\n'
            f'  && grep -qF "{self.deploy}" "{self.agents}/com.agent-infra.hub.plist" && exit 22\nexit 0\n'  # unhealthy only while the plist runs the bad deploy
        )
        # when a process started (stale-code check): long after any deploy unless a test says otherwise
        (self.bin / "ps").write_text(
            f'#!/bin/sh\ncat "{tmp}/started" 2>/dev/null || echo "Fri Jan  1 00:00:00 2100"\n'
        )
        # a deploy killed on the spot: its whole process group, and only if that is not the test's own
        (tmp / "killgroup").write_text(
            '[ "$(/bin/ps -o pgid= -p $$ | tr -d " ")" != "$TEST_PGID" ] && kill -KILL 0\n'
        )
        (self.bin / "launchctl").rename(self.bin / "launchctl.fake")
        (self.bin / "launchctl").write_text(
            f'#!/bin/sh\nif [ "$1" = bootstrap ] && [ -f "{tmp}/kill_at_bootstrap" ]; then rm "{tmp}/kill_at_bootstrap"; . "{tmp}/killgroup"; fi\n'
            f'exec "{self.bin}/launchctl.fake" "$@"\n'
        )
        for f in self.bin.iterdir():
            f.chmod(0o755)

    def plist(self, unit: str) -> str:
        return (self.agents / f"com.agent-infra.{unit}.plist").read_text()

    def run(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        e = {
            **os.environ, "PATH": f"{self.bin}:/usr/bin:/bin:/opt/homebrew/bin", "HOME": str(self.tmp / "home"),
            "AGENT_INFRA_DATA": str(self.data), "AGENT_INFRA_AGENTS": str(self.agents), "AGENT_INFRA_LOGS": str(self.tmp / "logs"),
            "LAUNCHD_PORT_PROBE": str(self.bin / "probe"), "PGREP": str(self.bin / "pgrep"), "CURL": str(self.bin / "curl"),
            "PS": str(self.bin / "ps"), "LAUNCHCTL": str(self.bin / "launchctl"), "LAUNCHD_SETTLE_S": "0",
            "LAUNCHD_POLL_S": "0", "LAUNCHD_GONE_S": "2", "LAUNCHD_FREE_PORTS_S": "2", "LAUNCHD_HEALTHY_S": "2", "LAUNCHD_VERIFY_S": "0",
            "LIBRARIAN_DIR": str(self.tmp / "librarian"), "DEPLOY_SOAK_S": "0", "DEPLOY_INDEXER_WAIT_S": "1", "TEST_PGID": str(os.getpgrp()), **env,
        }  # fmt: skip
        e.pop("AGENT_INFRA_DEPLOY", None)
        return subprocess.run(
            ["bash", str(self.src / "scripts" / "prod.sh"), *args],
            env=e,
            capture_output=True,
            text=True,
            timeout=180,
            cwd=self.src,
            start_new_session=True,  # a test may kill the deploy's whole group
        )

    def head(self) -> str:
        return git(self.deploy, "rev-parse", "HEAD")

    def verbs(self) -> list[str]:
        t = self.log.read_text() if self.log.exists() else ""
        return [x.split()[1] for x in t.splitlines()]


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    return Rig(tmp_path)


def test_dry_run_changes_nothing_and_lists_the_paths(rig):
    (rig.agents / "com.agent-infra.team-supervisor.plist").write_text(f"<plist>{rig.src}</plist>")
    r = rig.run("deploy", "--dry-run")
    assert r.returncode == 0, r.stdout + r.stderr
    assert not rig.deploy.exists() and not (rig.tmp / "uvlog").exists() and rig.verbs() == []
    assert str(rig.deploy) in r.stdout and rig.b[:7] in r.stdout
    assert "com.agent-infra.team-supervisor.plist" in r.stdout and "repoint" in r.stdout
    assert list(rig.agents.iterdir()) == [
        rig.agents / "com.agent-infra.team-supervisor.plist"
    ]  # no plist was rendered


def test_first_deploy_creates_the_worktree_renders_plists_at_it_and_restarts_in_order(rig):
    r = rig.run("deploy", rig.a)
    assert r.returncode == 0, r.stdout + r.stderr
    assert rig.head() == rig.a and (rig.deploy / ".git").exists()
    for u in (*SERVICES, "backup"):
        assert str(rig.deploy) in rig.plist(u) and str(rig.src) not in rig.plist(u).replace(
            str(rig.deploy), ""
        )
    v = rig.verbs()
    assert "kickstart" not in v and v.count("bootstrap") == 3
    order = [r.stdout.index(f">> {s}: restarted") for s in SERVICES]
    assert order == sorted(order)
    assert (
        str(rig.deploy) in (rig.tmp / "backups").read_text()
    )  # the backup ran from the NEW checkout, before any restart
    assert (rig.data / "deploy-plists.prev").is_dir() and not (rig.data / "deploy.lock").exists()
    assert "deployed " + rig.a[:7] in r.stdout


def test_second_deploy_moves_the_same_dir_and_status_prints_the_deployed_sha(rig):
    assert rig.run("deploy", rig.a).returncode == 0
    r = rig.run("deploy", rig.b)
    assert r.returncode == 0, r.stdout + r.stderr
    assert rig.head() == rig.b and rig.src != rig.deploy
    assert git(rig.src, "rev-parse", "HEAD") == rig.b  # the dev tree was never touched
    out = rig.run("status").stdout
    assert f"deployed {rig.b[:7]}" in out and "0 commit(s) ahead" in out


def test_a_deploy_installs_the_pane_scripts_where_the_skill_is(rig):
    """TYPE-ONCE: agents run the skill folder's copies, so they ship with the code."""
    (rig.src / "hub_teams").mkdir()
    (rig.src / "hub_teams" / "typeonce.py").write_text("")
    git(rig.src, "add", "-A")
    git(rig.src, "commit", "-q", "-m", "C")
    c = git(rig.src, "rev-parse", "HEAD")
    assert rig.run("deploy", rig.a).returncode == 0
    skill = rig.tmp / "home" / ".claude" / "skills" / "overnight-session" / "scripts"
    assert not skill.exists()  # a machine without the skill gets nothing
    skill.mkdir(parents=True)
    (skill / "send-to-agent.sh").write_text("raw")
    r = rig.run("deploy", c)
    assert r.returncode == 0, r.stdout + r.stderr
    new = (rig.deploy / "scripts" / "overnight" / "send-to-agent.sh").read_bytes()
    assert (skill / "send-to-agent.sh").read_bytes() == new and (
        skill / "send-to-agent.sh.bak"
    ).read_text() == "raw"


def test_a_deploy_tells_the_hub_which_commits_went_live_naming_the_source_repo(rig):
    (rig.data / "hub").mkdir(parents=True)
    rig.data.chmod(0o700)
    (rig.data / "hub").chmod(0o700)
    (rig.data / "hub" / "hub.db").write_text("")  # the fake uv never opens it
    assert rig.run("deploy", rig.a).returncode == 0
    assert "pipeline-refs" not in (rig.tmp / "uvlog").read_text()  # nothing was live before
    r = rig.run("deploy", rig.b)
    assert r.returncode == 0, r.stdout + r.stderr
    told = [
        x for x in (rig.tmp / "uvlog").read_text().splitlines() if "-m hub pipeline-refs" in x
    ]  # what ops runs
    assert len(told) == 1 and "pipeline cards NOT updated" not in r.stdout
    assert told[0].endswith(
        f"-m hub pipeline-refs deployed --repo {rig.src.resolve()} --range {rig.a}..{rig.b}"
    )


def test_a_rollback_over_a_migration_old_code_may_not_run_on_says_so(rig):
    """The database stays on the new schema: whoever reads the log must know where the next errors come from."""
    (rig.data / "hub").mkdir(parents=True)
    rig.data.chmod(0o700)
    (rig.data / "hub").chmod(0o700)
    (rig.data / "hub" / "hub.db").write_text("")
    folder = rig.src / "hub" / "db" / "migrations"
    (folder / "003_c.sql").write_text("CREATE TABLE c (id TEXT);\n")
    (folder / "004_d.sql").write_text("-- old names go\nDROP TABLE b;\n")
    git(rig.src, "add", "-A")
    git(rig.src, "commit", "-q", "-m", "C")
    c = git(rig.src, "rev-parse", "HEAD")
    assert rig.run("deploy", rig.a).returncode == 0
    plan = rig.run("deploy", c, "--dry-run").stdout
    assert "003_c.sql: the older code can run on it" in plan
    assert "004_d.sql: the older code may not run on it (drop table b)" in plan
    (rig.tmp / "bad_sha").write_text(c)
    assert rig.run("deploy", c).returncode == 1 and rig.head() == rig.a
    [look] = [x for x in (rig.tmp / "logs" / "deploy.log").read_text().splitlines() if "LOOK:" in x]
    assert "004_d.sql" in look and "003_c.sql" not in look


def test_a_failed_health_check_rolls_back_to_the_previous_sha_and_exits_nonzero(rig):
    (rig.data / "hub").mkdir(parents=True)
    rig.data.chmod(0o700)
    (rig.data / "hub").chmod(0o700)
    # `prod.sh hub` needs the file; the fake uv never opens it
    (rig.data / "hub" / "hub.db").write_text("")
    assert rig.run("deploy", rig.a).returncode == 0
    (rig.tmp / "bad_sha").write_text(rig.b)  # brain-mcp... every service is unhealthy on B
    r = rig.run("deploy", rig.b)
    assert r.returncode == 1, r.stdout + r.stderr
    assert rig.head() == rig.a  # back on A
    assert "ROLLBACK" in (rig.tmp / "logs" / "deploy.log").read_text()
    assert "rolled back to " + rig.a[:7] in (rig.tmp / "logs" / "deploy.log").read_text()
    assert str(rig.deploy) in rig.plist("hub")  # still at the deploy dir, not the dev tree
    assert not (rig.data / "deploy.lock").exists()
    # PIPELINE-DERIVE: after rolling back, the restored code puts the cards where git now says
    assert "-m hub pipeline-derive" in (rig.tmp / "uvlog").read_text()


def test_a_failed_first_deploy_rolls_back_to_the_dev_tree(rig):
    (rig.tmp / "bad_sha").write_text(rig.a)
    r = rig.run("deploy", rig.a)
    assert r.returncode == 1, r.stdout + r.stderr
    for u in SERVICES:
        assert str(rig.src) in rig.plist(u) and str(rig.deploy) not in rig.plist(u)
    assert "LOOK:" not in (rig.tmp / "logs" / "deploy.log").read_text()
    assert "rolled back to the dev tree" in (rig.tmp / "logs" / "deploy.log").read_text()


def test_a_failed_backup_restarts_nothing_and_keeps_the_previous_sha(rig):
    assert rig.run("deploy", rig.a).returncode == 0
    before = rig.verbs().count("bootstrap")
    (rig.tmp / "backup_fails").write_text("")
    r = rig.run("deploy", rig.b)
    assert r.returncode != 0 and "backup failed" in r.stderr
    assert rig.verbs().count("bootstrap") == before and rig.head() == rig.a


def test_only_merged_code_deploys_and_a_dirty_deploy_dir_is_refused(rig):
    git(rig.src, "switch", "-q", "-c", "feature")
    (rig.src / "x.txt").write_text("x")
    git(rig.src, "add", "x.txt")
    git(rig.src, "commit", "-q", "-m", "C")
    c = git(rig.src, "rev-parse", "HEAD")
    r = rig.run("deploy", c)
    assert r.returncode != 0 and "not on main" in r.stderr and not rig.deploy.exists()
    assert rig.run("deploy", "no-such-rev").returncode != 0
    assert rig.run("deploy", rig.a).returncode == 0
    (rig.deploy / "scripts" / "stray.txt").write_text("hand edit")
    r = rig.run("deploy", rig.b)
    assert r.returncode != 0 and "local changes" in r.stderr and rig.head() == rig.a


def test_install_from_the_dev_tree_is_refused_once_a_deploy_exists(rig):
    assert rig.run("deploy", rig.a).returncode == 0
    r = rig.run("install")
    assert r.returncode != 0 and "production runs from" in r.stderr


def test_extra_units_and_the_librarian_mcp_config_are_repointed(rig):
    (rig.tmp / "librarian").mkdir()
    (rig.tmp / "librarian" / ".mcp.json").write_text(f'{{"args": ["--directory", "{rig.src}"]}}')
    sup = rig.agents / "com.agent-infra.team-supervisor.plist"
    sup.write_text(f"<plist><dict><key>k</key><string>{rig.src}</string></dict></plist>")
    other = rig.agents / "com.agent-infra.hub-node.plist"
    other.write_text("<plist><dict><key>k</key><string>/somewhere/else</string></dict></plist>")
    r = rig.run("deploy", rig.a)
    assert r.returncode == 0, r.stdout + r.stderr
    assert str(rig.deploy) in sup.read_text() and str(rig.src) not in sup.read_text()
    assert (
        other.read_text()
        == "<plist><dict><key>k</key><string>/somewhere/else</string></dict></plist>"
    )  # not ours: untouched
    assert str(rig.deploy) in (rig.tmp / "librarian" / ".mcp.json").read_text()


def test_a_deploy_brings_the_librarians_instructions_along(rig):
    folder = rig.tmp / "librarian"
    folder.mkdir()
    (folder / "CLAUDE.md").write_text("old words\n")
    (folder / ".conversation-started").write_text("1790000000\n")
    assert rig.run("deploy", rig.a).returncode == 0
    ours = (rig.deploy / "integrations" / "librarian" / "CLAUDE.md").read_text()
    assert (folder / "CLAUDE.md").read_text() == ours
    assert (
        folder / ".conversation-started"
    ).read_text() == "0\n"  # the watchdog starts a fresh one
    (folder / ".conversation-started").write_text("1790000000\n")
    assert rig.run("deploy", rig.a).returncode == 0
    assert (folder / ".conversation-started").read_text() == "1790000000\n"  # nothing new


def test_a_failed_first_deploy_leaves_nothing_deployed_and_a_second_failure_still_rolls_back_to_the_dev_tree(
    rig,
):
    (rig.tmp / "bad_sha").write_text(rig.a)
    assert rig.run("deploy", rig.a).returncode == 1
    assert not rig.deploy.exists()  # the worktree on the bad sha is gone
    assert "deployed: not yet" in rig.run("status").stdout
    assert (
        rig.run("deploy", rig.a).returncode == 1
    )  # fails again: back to the dev tree, not to the bad sha
    for u in SERVICES:
        assert str(rig.src) in rig.plist(u) and str(rig.deploy) not in rig.plist(u)
    assert not rig.deploy.exists() and "deployed: not yet" in rig.run("status").stdout


def test_a_failed_backup_on_the_first_deploy_removes_the_deploy_dir(rig):
    (rig.tmp / "backup_fails").write_text("")
    r = rig.run("deploy", rig.a)
    assert r.returncode != 0 and "backup failed" in r.stderr
    assert not rig.deploy.exists() and "deployed: not yet" in rig.run("status").stdout
    assert rig.verbs().count("bootstrap") == 0


def test_the_path_rewrite_leaves_sibling_paths_alone(rig):
    wt = f"{rig.src}-wt/eng3"  # like agent-infra-wt/eng3 next to agent-infra
    sup = rig.agents / "com.agent-infra.team-supervisor.plist"
    sup.write_text(
        f"<plist><dict><key>a</key><string>{rig.src}</string><key>b</key><string>{wt}/x</string></dict></plist>"
    )
    assert rig.run("deploy", rig.a).returncode == 0
    t = sup.read_text()
    assert f"<string>{rig.deploy}</string>" in t and f"<string>{wt}/x</string>" in t
    other = (
        rig.agents / "com.agent-infra.selftest.plist"
    )  # only a sibling path: not ours, not touched, not reloaded
    other.write_text(f"<plist><dict><key>a</key><string>{wt}</string></dict></plist>")
    before = rig.verbs().count("bootstrap")
    assert rig.run("deploy", rig.a).returncode == 0
    assert other.read_text() == f"<plist><dict><key>a</key><string>{wt}</string></dict></plist>"
    assert rig.verbs().count("bootstrap") == before + 3  # the three services only


def test_a_deploy_asks_the_pipeline_gate_about_its_range(rig):
    (rig.data / "hub").mkdir(parents=True)
    rig.data.chmod(0o700)
    (rig.data / "hub").chmod(0o700)
    (rig.data / "hub" / "hub.db").write_text("")
    assert rig.run("deploy", rig.a).returncode == 0
    r = rig.run("deploy", rig.b)
    assert r.returncode == 0, r.stdout + r.stderr  # the check ran and said nothing
    asked = [
        x
        for x in (rig.tmp / "uvlog").read_text().splitlines()
        if "-m hub pipeline-check-deploy" in x
    ]
    assert len(asked) == 1 and asked[0].endswith(f"--range {rig.a}..{rig.b}")


def test_a_deploy_with_no_range_still_derives_the_cards_from_git(rig):
    """CARD-TRUTH: a first deploy or a re-run of the same sha has no prev..want to name, but the cards must still follow git."""
    (rig.data / "hub").mkdir(parents=True)
    rig.data.chmod(0o700)
    (rig.data / "hub").chmod(0o700)
    (rig.data / "hub" / "hub.db").write_text("")
    r = rig.run("deploy", rig.a)  # nothing was live before: no range
    assert r.returncode == 0, r.stdout + r.stderr
    log = (rig.tmp / "uvlog").read_text()
    assert "-m hub pipeline-derive" in log and "pipeline-refs" not in log
    assert rig.run("deploy", rig.a).returncode == 0  # the same sha again
    assert (rig.tmp / "uvlog").read_text().count("-m hub pipeline-derive") == 2
    assert (
        rig.run("deploy", rig.b).returncode == 0
    )  # a range: refs (which derives itself), no extra call
    after = (rig.tmp / "uvlog").read_text()
    assert after.count("-m hub pipeline-derive") == 2 and after.count("-m hub pipeline-refs") == 1


# ---------------------------------------------------------------- DEPLOY-RESTARTS-ALL
def _job(rig, unit: str, keep: bool, loaded: bool = True) -> None:
    """A job already repointed at the deploy dir by an earlier deploy (it no longer names the dev tree)."""
    alive = "<key>KeepAlive</key><true/>" if keep else ""
    (rig.agents / f"com.agent-infra.{unit}.plist").write_text(
        '<?xml version="1.0" encoding="UTF-8"?><plist version="1.0"><dict>'
        f"<key>k</key><string>{rig.deploy}/scripts/x.sh</string>{alive}</dict></plist>"
    )
    if loaded:
        (rig.state / "loaded" / f"com.agent-infra.{unit}").touch()


def _boots(rig, unit: str) -> int:
    return sum(
        1
        for x in rig.log.read_text().splitlines()
        if x.startswith("launchctl bootstrap") and x.endswith(f"com.agent-infra.{unit}.plist")
    )


def test_a_deploy_reloads_the_nightly_backup_so_that_its_new_plist_counts(rig):
    """launchd keeps the arguments a job was loaded with. On 1 Jan a deploy wrote a new plist and the old command went on."""
    label = "com.agent-infra.backup"
    assert rig.run("deploy", rig.a).returncode == 0
    assert (
        _boots(rig, "backup") == 0 and not (rig.state / "loaded" / label).exists()
    )  # never loaded: left alone
    (rig.state / "loaded" / label).touch()
    (rig.state / f"waiting.{label}").touch()
    assert rig.run("deploy", rig.b).returncode == 0
    assert _boots(rig, "backup") == 1 and "<string>--files</string>" in rig.plist("backup")
    (rig.state / f"waiting.{label}").unlink()  # it is at work: not cut off
    r = rig.run("deploy", rig.a)
    assert (
        r.returncode == 0 and _boots(rig, "backup") == 1 and "backup: it is running now" in r.stdout
    )


def test_a_rollback_gives_the_nightly_backup_its_old_plist_back(rig):
    label = "com.agent-infra.backup"
    assert rig.run("deploy", rig.a).returncode == 0
    (rig.state / "loaded" / label).touch()
    (rig.state / f"waiting.{label}").touch()
    (rig.tmp / "bad_sha").write_text(rig.b)
    assert rig.run("deploy", rig.b).returncode == 1 and rig.head() == rig.a
    assert _boots(rig, "backup") == 1 and (rig.state / "loaded" / label).exists()


def test_every_deploy_restarts_every_long_running_job_of_the_deploy_dir(rig):
    assert rig.run("deploy", rig.a).returncode == 0
    for unit in ("hub-node", "team-supervisor", "something-new"):
        _job(rig, unit, keep=True)
    _job(rig, "selftest", keep=False)  # scheduled: each run reads the new code by itself
    _job(rig, "idle-one", keep=True, loaded=False)
    rig.log.write_text("")
    r = rig.run("deploy", rig.b)
    assert r.returncode == 0, r.stdout + r.stderr
    assert [_boots(rig, u) for u in ("hub-node", "team-supervisor", "something-new")] == [1, 1, 1]
    assert _boots(rig, "selftest") == 0 and _boots(rig, "idle-one") == 0
    assert "idle-one: not loaded: left alone" in r.stdout
    assert [_boots(rig, u) for u in SERVICES] == [1, 1, 1]  # not restarted twice


def test_a_job_that_does_not_stay_up_fails_the_deploy_by_name(rig):
    assert rig.run("deploy", rig.a).returncode == 0
    _job(rig, "hub-node", keep=True)
    (rig.state / "not_running").touch()
    r = rig.run("deploy", rig.b, LAUNCHD_VERIFY_S="0")
    assert r.returncode == 1 and "hub-node: restarted but NOT healthy" in r.stdout


def test_status_flags_a_job_that_started_before_the_deploy(rig):
    assert rig.run("deploy", rig.a).returncode == 0
    _job(rig, "hub-node", keep=True)
    fresh = rig.run("status")
    assert "stale code: none" in fresh.stdout, fresh.stdout + fresh.stderr
    (rig.tmp / "started").write_text("Tue Dec  2 15:59:00 2025\n")
    old = rig.run("status")
    assert old.returncode != 0
    assert "stale code: hub-node (pid 123) started before the deploy" in old.stdout


def test_a_lock_folder_of_a_killed_deploy_does_not_keep_the_next_one_out(rig):
    (rig.data / "deploy.lock").mkdir(parents=True)
    (rig.data / "deploy.lock" / "ours").write_text("")
    rig.data.chmod(0o700)
    r = rig.run("deploy", rig.a)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "the last deploy was killed" in r.stdout and not (rig.data / "deploy.lock").exists()


def test_an_older_deploys_folder_stops_this_one_while_it_is_young(rig):
    (rig.data / "deploy.lock").mkdir(parents=True)
    rig.data.chmod(0o700)
    r = rig.run("deploy", rig.a)
    assert r.returncode == 1 and "another deploy is running" in r.stderr and not rig.deploy.exists()
    old = time.time() - 2 * 3600
    os.utime(rig.data / "deploy.lock", (old, old))
    r = rig.run("deploy", rig.a)
    assert r.returncode == 0, r.stdout + r.stderr


def test_a_second_deploy_is_refused_while_one_holds_the_lock(rig):
    rig.data.mkdir(parents=True, exist_ok=True)
    rig.data.chmod(0o700)
    fd = hold.take(str(rig.data))
    assert fd is not None
    try:
        r = rig.run("deploy", rig.a)
        assert r.returncode == 75 and "another deploy is running" in r.stderr
        assert not rig.deploy.exists()
        assert rig.run("deploy", "--dry-run", rig.a).returncode == 0  # looking changes nothing
    finally:
        os.close(fd)


# ------------------------------------------------------------------- steps, killed deploys, Google away, the soak, last resort


def step(rig) -> dict:
    return json.loads((rig.data / "run" / "deploy.json").read_text())


def test_the_steps_are_written_down_and_end_at_done(rig):
    assert rig.run("deploy", rig.a).returncode == 0
    assert rig.run("deploy", rig.b).returncode == 0
    got = step(rig)
    assert (got["from"], got["to"], got["step"], got["service"]) == (rig.a, rig.b, "done", "")


@pytest.mark.parametrize(
    ("switch", "at"), [("kill_at_bootstrap", "restarting"), ("kill_in_soak", "soak")]
)
def test_a_killed_deploy_leaves_its_step_and_the_next_one_starts(rig, switch, at):
    assert rig.run("deploy", rig.a).returncode == 0
    (rig.tmp / switch).write_text("")
    (rig.tmp / "watched").write_text(rig.b)
    r = rig.run("deploy", rig.b, DEPLOY_SOAK_S="3", DEPLOY_SOAK_EVERY_S="1")
    assert r.returncode == -signal.SIGKILL, r.stdout + r.stderr
    assert step(rig)["step"] == at and (rig.data / "deploy.lock" / "ours").exists()
    assert not hold.deploying(
        str(rig.data)
    )  # nobody is at work: the watchdog and the cards know it
    r = rig.run("deploy", rig.b)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "the last deploy was killed" in r.stdout and step(rig)["step"] == "done"


def red_indexer(rig, source: str | None, tried: float = 3) -> None:
    (rig.tmp / "indexer_sha").write_text(rig.b)
    (rig.tmp / "indexer_body").write_text(
        json.dumps({"healthy": False, "error_source": source, "seconds_since_try": tried})
    )


@pytest.mark.parametrize("source", ["google", "neo4j", "network"])
def test_an_indexer_that_waits_for_somebody_else_is_no_reason_to_roll_back(rig, source):
    assert rig.run("deploy", rig.a).returncode == 0
    red_indexer(rig, source)
    r = rig.run("deploy", rig.b)
    assert r.returncode == 0, r.stdout + r.stderr
    assert rig.head() == rig.b and f"the Brain indexer waits for {source}" in r.stdout


@pytest.mark.parametrize(("source", "tried"), [("ours", 3), (None, 3), ("google", 900)])
def test_an_indexer_that_is_red_for_no_proven_outside_reason_rolls_back(rig, source, tried):
    assert rig.run("deploy", rig.a).returncode == 0
    red_indexer(rig, source, tried)
    r = rig.run("deploy", rig.b)
    assert r.returncode == 1 and rig.head() == rig.a, r.stdout + r.stderr
    assert step(rig)["step"] == "rolled_back"


@pytest.mark.parametrize(
    ("switch", "says"), [("dies", "did not stay up"), ("loop_ended", "a background loop")]
)
def test_the_soak_rolls_back_a_hub_that_dies_or_loses_a_loop_after_its_checks(rig, switch, says):
    assert rig.run("deploy", rig.a).returncode == 0
    (rig.data / "hub").mkdir(parents=True, exist_ok=True)
    (rig.data / "hub" / "hub.db.owner").write_text('{"pid": 1}')
    (rig.tmp / switch).write_text("")
    (rig.tmp / "watched").write_text(rig.b)
    r = rig.run("deploy", rig.b, DEPLOY_SOAK_S="3", DEPLOY_SOAK_EVERY_S="1")
    assert r.returncode == 1 and says in r.stdout, r.stdout + r.stderr
    assert rig.head() == rig.a and step(rig)["step"] == "rolled_back"


@pytest.mark.parametrize(("new", "passes"), [(False, True), (True, False)])
def test_a_loop_that_had_ended_before_the_switch_holds_no_release_back(rig, new, passes):
    assert rig.run("deploy", rig.a).returncode == 0
    (rig.tmp / "bridge_down").write_text("")  # before and after
    if new:
        (rig.tmp / "loop_ended").write_text("")  # ... and this release ends one more
        (rig.tmp / "watched").write_text(rig.b)
    r = rig.run("deploy", rig.b, DEPLOY_SOAK_S="2", DEPLOY_SOAK_EVERY_S="1")
    assert (r.returncode == 0) is passes, r.stdout + r.stderr
    assert rig.head() == (rig.b if passes else rig.a)
    assert passes or "ended since the switch: rules\n" in r.stdout


def test_a_deploy_whose_lock_holder_was_killed_but_still_runs_keeps_the_next_one_out(rig):
    alive = subprocess.Popen(["/bin/sleep", "60"])
    try:
        born = subprocess.run(["/bin/ps", "-o", "lstart=", "-p", str(alive.pid)], capture_output=True, text=True, check=True).stdout  # fmt: skip
        (rig.data / "deploy.lock").mkdir(parents=True)
        (rig.data / "deploy.lock" / "ours").write_text(f"{alive.pid} {' '.join(born.split())}\n")
        rig.data.chmod(0o700)
        r = rig.run("deploy", rig.a)
        assert r.returncode == 1 and "is still running" in r.stderr and not rig.deploy.exists()
    finally:
        alive.kill()
        alive.wait()
    r = rig.run("deploy", rig.a)  # it is gone: its folder is a left-over
    assert r.returncode == 0, r.stdout + r.stderr


def test_a_lock_holder_that_ended_but_is_still_listed_keeps_nobody_out(rig):
    """`ps` lists a killed process with its start time until its parent collects it (seconds on a busy Linux machine)."""
    dead = subprocess.Popen(["/bin/sleep", "60"])
    try:
        ps = ["/bin/ps", "-o", "stat=", "-o", "lstart=", "-p", str(dead.pid)]
        born = subprocess.run(ps, capture_output=True, text=True, check=True).stdout.split()[1:]
        dead.kill()
        end = time.monotonic() + 10
        while not subprocess.run(ps, capture_output=True, text=True).stdout.startswith("Z"):
            assert time.monotonic() < end  # it ended; its entry stays until the wait() below
            time.sleep(0.02)
        (rig.data / "deploy.lock").mkdir(parents=True)
        (rig.data / "deploy.lock" / "ours").write_text(f"{dead.pid} {' '.join(born)}\n")
        rig.data.chmod(0o700)
        r = rig.run("deploy", rig.a)
        assert r.returncode == 0, r.stdout + r.stderr
    finally:
        dead.kill()
        dead.wait()


def test_a_folder_taken_while_this_deploy_looks_stops_it(rig):
    """An older deploy can take the folder between the look and the `mkdir`: this one stops and leaves that folder alone."""
    real = shutil.which("mkdir")
    (rig.bin / "mkdir").write_text(
        f'#!/bin/sh\nfor last; do :; done\ncase "$last" in */deploy.lock) "{real}" "$last" ;; esac\nexec "{real}" "$@"\n'
    )
    (rig.bin / "mkdir").chmod(0o755)
    rig.data.mkdir(parents=True, exist_ok=True)
    rig.data.chmod(0o700)
    r = rig.run("deploy", rig.a)
    assert r.returncode == 1 and "another deploy is running" in r.stderr, r.stdout + r.stderr
    assert (rig.data / "deploy.lock").is_dir() and not rig.deploy.exists()


def test_a_deploy_says_so_when_it_starts_a_service_that_was_stopped_on_purpose(rig):
    assert rig.run("deploy", rig.a).returncode == 0
    own = str(rig.data / "run" / "off")  # where prod.sh looks when no test says otherwise
    assert (
        rig.run(
            "stop", "brain-mcp", "--why", "moving the graph", AGENT_INFRA_OFF_DIR=own
        ).returncode
        == 0
    )
    assert (rig.data / "run" / "off" / "com.agent-infra.brain-mcp.json").exists()
    r = rig.run("deploy", rig.b, AGENT_INFRA_OFF_DIR=own)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "brain-mcp: was stopped on purpose" in r.stdout and "hub: was stopped" not in r.stdout
    assert not (rig.data / "run" / "off" / "com.agent-infra.brain-mcp.json").exists()


def test_a_hub_that_stays_up_passes_the_soak(rig):
    r = rig.run("deploy", rig.a, DEPLOY_SOAK_S="2", DEPLOY_SOAK_EVERY_S="1")
    assert r.returncode == 0 and "soak: watching the hub for 2s" in r.stdout, r.stdout + r.stderr


def test_a_failed_rollback_leaves_no_service_switched_off(rig):
    assert rig.run("deploy", rig.a).returncode == 0
    loaded = rig.state / "loaded" / "com.agent-infra.brain-indexer"
    loaded.unlink()  # restart_all stops at the hub, so only the last resort can load this one
    (rig.tmp / "all_bad").write_text("")
    r = rig.run("deploy", rig.b)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "ROLLBACK FAILED too: not healthy: hub brain-mcp brain-indexer" in r.stdout
    assert loaded.exists() and step(rig)["step"] == "failed"


def test_a_deploy_puts_the_keeper_in_the_watchdogs_place_and_only_there(rig):
    assert rig.run("deploy", rig.a).returncode == 0
    assert not (
        rig.agents / "com.agent-infra.keeper.plist"
    ).exists()  # neither was here: nothing new by itself
    (rig.agents / "com.agent-infra.watchdog.plist").write_text("<plist/>")
    r = rig.run("deploy", rig.b, SKIP_LINT="1", KEEPER_PYTHONS=sys.executable)
    assert r.returncode == 0 and "keeper: the new version runs" in r.stdout, r.stdout + r.stderr
    assert not (rig.agents / "com.agent-infra.watchdog.plist").exists()
    assert f"{rig.deploy}/scripts/keeper.sh" in rig.plist("keeper")
    assert (rig.data / "run" / "keeper.good" / "keeper_run.py").exists()
