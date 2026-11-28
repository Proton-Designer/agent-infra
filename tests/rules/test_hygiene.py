# ruff: noqa: F811, ASYNC221  (the re-exported `hub` fixture; one CLI run from an async test)
"""RULES.md "Enforcement": the board follows git and the clock (hub/rules/hygiene.py), and the provisioner asks the rules."""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from hub.auth.deps import AuthContext
from hub.delivery import tasks as dtasks
from hub.limits import get_limits
from hub.rooms.errors import HubError
from hub.rules import hygiene
from hub.rules import service as rules
from hub.teams import pipeline
from tests.console.test_console import login
from tests.teams.conftest import hub, make_team  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]
E1, E2, LEAD = "kg2-engineer-1", "kg2-engineer-2", "kg2-lead-1"
REPO = "/Users/x/dev/kg2"  # make_team's home_dir


async def card(t: Any, title: str, who: str = E1, to: str = "in_progress") -> str:
    r = await t.call("lead", "POST", "/v1/teams/kg2/tasks", json={"title": title, "assignee": who})
    assert r.status_code == 201, r.text
    tid = r.json()["id"]
    path = {"backlog": [], "in_progress": ["in_progress"], "review": ["in_progress", "review"]}[to]
    for stage in path:
        r = await t.call("lead", "PUT", f"/v1/tasks/{tid}/stage", json={"stage": stage})
        assert r.status_code == 200, r.text
    return tid


async def state_of(hub: Any, tid: str) -> str:
    return (await hub.db.fetchone("SELECT state FROM tasks WHERE message_id=?", (tid,)))["state"]


def test_refs_are_read_from_subjects():
    ids, tasks = hygiene.refs_in(
        [
            "Merge branch 'eng1-task-249'",
            "TASK-245b: fix",
            "R1 01M8DTMNG0K4W45V976S3RGDTG done",
            "MYTASK-3x",
        ]
    )
    assert ids == ["01M8DTMNG0K4W45V976S3RGDTG"] and tasks == ["TASK-249", "TASK-245B"]


async def test_merged_goes_to_review_and_deployed_completes_once(hub):
    t = await make_team(hub)
    named = await card(t, "TASK-24 joiners")
    other = await card(t, "TASK-245 another one", E2)  # a longer number is not the same task
    later = await card(t, "TASK-24 follow-up", E2, "backlog")  # never started: by id only
    about = await card(t, "Follow-up to TASK-24: tidy", E2)  # mentions it, is not it
    by_id = await card(t, "no number here", E2, "backlog")
    subjects = [f"TASK-24: done, also {by_id}"]
    away = await hygiene.apply_refs(hub.db, None, "merged", "a" * 40, ["TASK-24"], "/Users/x/o")
    assert away.moved == []  # only one team has such a card, but the commit is in another repo
    done = await hygiene.apply_refs(hub.db, None, "merged", "a" * 40, subjects, REPO)
    assert sorted(done.moved) == sorted([named, by_id])
    assert [await state_of(hub, i) for i in (named, other, later, about, by_id)] == [
        "review", "working", "submitted", "working", "review",
    ]  # fmt: skip
    note = await hub.db.fetchone(
        "SELECT body, sender_id FROM messages WHERE thread_root=? AND kind='task_update' ORDER BY rowid DESC",
        (named,),
    )
    assert note["body"] == f"task review: merged {'a' * 12}" and note["sender_id"] == "system"
    assert (await hygiene.apply_refs(hub.db, None, "merged", "a" * 40, subjects, REPO)).moved == []
    done = await hygiene.apply_refs(hub.db, None, "deployed", "b" * 40, ["TASK-24: done"], REPO)
    assert done.moved == [named] and await state_of(hub, named) == "completed"
    assert await state_of(hub, later) == "submitted"
    done = await hygiene.apply_refs(hub.db, None, "deployed", "b" * 40, [f"{later} out"], REPO)
    assert done.moved == [later]


async def test_blocked_cards_and_agents_with_the_rule_off_are_left_alone(hub):
    t = await make_team(hub)
    blocked = await card(t, "TASK-7 waits")
    r = await t.call(
        "lead", "POST", f"/v1/tasks/{blocked}/block",
        json={"on_kind": "owner", "on_id": "ayman", "reason": "needs a sign-in"},
    )  # fmt: skip
    assert r.status_code == 200, r.text
    off = await card(t, "TASK-8 other", E2)
    await rules.add_rule(
        hub.db, "ayman", "default",
        {"scope_kind": "agent", "scope_id": E2, "rule_key": "pipeline_hygiene", "value": False},
    )  # fmt: skip
    done = await hygiene.apply_refs(hub.db, None, "deployed", "c" * 40, ["TASK-7 TASK-8"], REPO)
    assert done.moved == [] and done.skipped == [f"{blocked}: blocked"]
    assert await state_of(hub, off) == "working"


async def test_a_task_number_two_teams_use_goes_to_the_repo_s_team(hub):
    a = await make_team(hub)
    b = await make_team(hub, "other", "Other", home_dir="/Users/x/dev/other")
    mine = await card(a, "TASK-3 here")
    r = await b.call("owner", "POST", "/v1/teams/other/tasks", json={"title": "TASK-3 there"})
    theirs = r.json()["id"]
    found = await hygiene.apply_refs(hub.db, None, "merged", "d" * 40, ["TASK-3: done"], REPO)
    assert found.moved == [mine] and await state_of(hub, theirs) == "submitted"


async def test_a_review_card_completes_when_the_commit_it_names_is_in(hub):
    t = await make_team(hub)
    sha, away = "1a2b3c4" + "0" * 33, "9f8e7d6" + "0" * 33
    seen = await card(t, "Review live-one @1a2b3c4 (one liveness)", E2, "review")
    again = await card(t, "Re-check live-one @1a2b3c4", E2, "review")
    open_still = await card(t, "Review the rest @1a2b3c4", E2)  # not handed in yet
    other = await card(t, "Review other work @9f8e7d6", E2, "review")  # that commit is not in
    bare = await card(t, "Review the design", E2, "review")  # nothing links it
    build = await card(t, "build it @1a2b3c4", E1, "review")  # not a review card
    done = await hygiene.apply_refs(
        hub.db, None, "merged", "f" * 40, ["merge"], REPO, fresh={"f" * 40}, reached={sha, "f" * 40}
    )  # the reviewed commit reached main earlier: still counts
    assert sorted(done.moved) == sorted([seen, again])
    assert [await state_of(hub, i) for i in (seen, again, open_still, other, bare, build)] == [
        "completed", "completed", "working", "review", "review", "review",
    ]  # fmt: skip
    done = await hygiene.apply_refs(
        hub.db, None, "deployed", away, ["x"], "/Users/x/o", fresh={away}, reached={away}
    )
    assert done.moved == [] and await state_of(hub, other) == "review"  # another repo
    done = await hygiene.apply_refs(
        hub.db, None, "deployed", away, ["x"], REPO, fresh={away}, reached={away}
    )
    assert done.moved == [other]


async def test_a_nudge_that_was_stored_is_never_sent_twice(hub, monkeypatch):
    from hub.messages import service as messages

    t = await make_team(hub)
    await t.call("owner", "PATCH", "/v1/teams/kg2", json={"status": "running"})
    tid = await card(t, "long job")

    async def broken(*a: Any, **kw: Any) -> None:
        raise RuntimeError("push failed")

    monkeypatch.setattr(messages, "notify_committed", broken)
    async with hub.db.write() as c:
        old = (datetime.now(UTC) - timedelta(hours=3)).isoformat().replace("+00:00", "Z")
        await c.execute("UPDATE tasks SET updated_at=? WHERE message_id=?", (old, tid))
        await c.execute(
            "INSERT INTO audit_log(id, at, agent_id, action) VALUES ('act2', ?, ?, 'message.send')",
            (datetime.now(UTC).isoformat().replace("+00:00", "Z"), E1),
        )
    await hygiene.sweep(hub.db, hub.app.state)
    await hygiene.sweep(hub.db, hub.app.state)
    assert await nudges(hub) == 1


async def violations(hub: Any) -> list[tuple[str, str]]:
    rows = await hub.db.fetchall("SELECT agent_id, rule_key FROM rule_violations ORDER BY rowid")
    return [(r["agent_id"], r["rule_key"]) for r in rows]


async def nudges(hub: Any) -> int:
    row = await hub.db.fetchone(
        "SELECT COUNT(*) AS n FROM messages WHERE data LIKE '%pipeline_stale%'"
    )
    return row["n"]


async def test_a_stale_card_nudges_its_active_assignee_once(hub):
    t = await make_team(hub)
    await t.call("owner", "PATCH", "/v1/teams/kg2", json={"status": "running"})
    tid = await card(t, "long job")
    state = hub.app.state
    assert await hygiene.sweep(hub.db, state) == []  # updated just now
    later = datetime.now(UTC) + timedelta(seconds=hygiene.STALE_S + 60)
    assert await hygiene.sweep(hub.db, state, later) == []  # idle by then: nobody to nudge
    async with (
        hub.db.write() as c
    ):  # active at the time of the sweep, the card untouched for 3 hours
        old = (datetime.now(UTC) - timedelta(hours=3)).isoformat().replace("+00:00", "Z")
        await c.execute("UPDATE tasks SET updated_at=? WHERE message_id=?", (old, tid))
        await c.execute(
            "INSERT INTO audit_log(id, at, agent_id, action) VALUES ('act1', ?, ?, 'message.send')",
            (datetime.now(UTC).isoformat().replace("+00:00", "Z"), E1),
        )
    assert await hygiene.sweep(hub.db, state) == [E1]
    assert await hygiene.sweep(hub.db, state) == [] and await nudges(hub) == 1
    assert await violations(hub) == [(E1, "pipeline_hygiene")]


async def test_more_cards_in_flight_than_allowed_is_a_violation_once(hub):
    t = await make_team(hub)
    await t.call("owner", "PATCH", "/v1/teams/kg2", json={"status": "running"})
    await rules.add_rule(
        hub.db,
        "ayman",
        "default",
        {"scope_kind": "all", "rule_key": "max_tasks_in_flight", "value": 1},
    )
    await card(t, "first")
    await hygiene.sweep(hub.db, hub.app.state)
    assert await violations(hub) == []
    await card(t, "second")
    await hygiene.sweep(hub.db, hub.app.state)
    await hygiene.sweep(hub.db, hub.app.state)
    assert await violations(hub) == [(E1, "max_tasks_in_flight")]


async def test_the_cli_moves_cards_named_by_a_git_range(hub, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    t = await make_team(hub, home_dir=str(repo))
    tid = await card(t, "TASK-55 cli")

    def git(*args: str) -> str:
        out = subprocess.run(
            ["git", "-C", str(repo), "-c", "user.name=a", "-c", "user.email=a@b", *args],
            check=True, capture_output=True, text=True,
        )  # fmt: skip
        return out.stdout.strip()

    git("init", "-q", "-b", "main")
    git("commit", "-q", "--allow-empty", "-m", "start")
    old = git("rev-parse", "HEAD")
    git("commit", "-q", "--allow-empty", "-m", "TASK-55: done")
    new = git("rev-parse", "HEAD")
    path = (await hub.db.fetchone("PRAGMA database_list"))["file"]
    # what a deploy or a worktree passes is not the team's folder itself: the repository behind it counts
    other = tmp_path / "deploy checkout"
    git("worktree", "add", "-q", "--detach", str(other))
    p = subprocess.run(
        [sys.executable, "-m", "hub", "pipeline-refs", "deployed", "--repo", str(other), "--range",
         f"{old}..{new}", "--db", path],
        cwd=ROOT, capture_output=True, text=True, timeout=60, check=False,
    )  # fmt: skip
    assert p.returncode == 0, p.stderr
    assert f"1 card(s) moved {tid}" in p.stdout and await state_of(hub, tid) == "completed"


def test_the_installed_hooks_report_only_what_reaches_main_and_spare_foreign_hooks(tmp_path):
    repo, deploy, seen = tmp_path / "repo", tmp_path / "deploy", tmp_path / "seen"
    (deploy / "scripts").mkdir(parents=True)
    fake = deploy / "scripts" / "prod.sh"
    fake.write_text(f'#!/bin/sh\necho "$@" >> "{seen}"\nexit 7\n')  # a failing hub never fails git
    fake.chmod(0o755)
    repo.mkdir()
    env = {**os.environ, "AGENT_INFRA_DEPLOY": str(deploy), "GIT_CONFIG_GLOBAL": "/dev/null"}

    def git(*args: str) -> str:
        out = subprocess.run(
            ["git", "-C", str(repo), "-c", "user.name=a", "-c", "user.email=a@b", *args],
            check=True, capture_output=True, text=True, env=env,
        )  # fmt: skip
        return out.stdout.strip()

    def install(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(ROOT / "scripts" / "install-git-hooks.sh"), *args, str(repo)],
            capture_output=True, text=True, check=False, env=env,
        )  # fmt: skip

    git("init", "-q", "-b", "main")
    git("commit", "-q", "--allow-empty", "-m", "start")
    assert install().returncode == 0 and install().returncode == 0
    git("checkout", "-q", "-b", "topic")
    git("commit", "-q", "--allow-empty", "-m", "TASK-1 on a branch")
    assert not seen.exists()  # nothing reached main yet
    git("checkout", "-q", "main")
    before = git("rev-parse", "HEAD")
    git("merge", "-q", "--no-ff", "-m", "Merge TASK-1", "topic")
    head = git("rev-parse", "HEAD")
    assert seen.read_text().splitlines() == [
        f"hub pipeline-refs merged --repo {repo.resolve()} --range {before}..{head}"
    ]
    git("commit", "-q", "--allow-empty", "-m", "TASK-2 straight on main")
    assert seen.read_text().splitlines()[-1].endswith(f"{head}..{git('rev-parse', 'HEAD')}")
    assert install("--uninstall").returncode == 0 and not (repo / ".git/hooks/post-merge").exists()
    (repo / ".git/hooks/post-merge").write_text("#!/bin/sh\necho mine\n")
    got = install()
    assert got.returncode == 1 and "not ours" in got.stderr
    assert (repo / ".git/hooks/post-merge").read_text() == "#!/bin/sh\necho mine\n"


async def test_the_run_spec_says_per_member_who_may_not_start_subagents(hub):
    t = await make_team(hub)
    await make_team(hub, "agent-hub", "Agent hub", home_dir="/Users/x/dev/ah")
    await rules.add_rule(
        hub.db,
        "ayman",
        "default",
        {"scope_kind": "agent", "scope_id": E2, "rule_key": "no_subagents", "value": True},
    )

    async def spec(team: str) -> dict[str, bool | None]:
        run = await hub.db.fetchone(
            "SELECT run_id FROM provision_runs WHERE team_id=? AND step='_run' ORDER BY rowid DESC",
            (team,),
        )
        r = await t.call("owner", "GET", f"/v1/provision-runs/{run['run_id']}/spec")
        assert r.status_code == 200, r.text
        return {m["agent_id"]: m["no_subagents"] for m in r.json()["members"]}

    assert await spec("kg2") == {LEAD: False, E1: False, E2: True}
    # a mode forbids them for a while: not written into launch settings (the member's rules gate enforces it)
    await rules.activate(hub.db, "ayman", "overnight-build", "all")
    assert (await spec("kg2"))[E1] is False
    assert (await rules.value(hub.db, E1, "no_subagents")) is True


async def test_the_teams_page_switch_is_the_rule(hub):
    t = await make_team(hub)
    for on in (True, False):
        r = await t.call("owner", "PATCH", "/v1/teams/kg2", json={"policies": {"no_subagents": on}})
        assert r.status_code == 200, r.text
        assert bool(await rules.value(hub.db, E1, "no_subagents")) is on


# ---------------------------------------------------------------- cards that name their own work (live finding on 490d644)
def test_the_commit_ids_a_hand_in_gives_as_its_work():
    for note, want in (
        ("eng3-rules-enforce @2047c70", ["2047c70"]),
        ("eng3-card-sha@1a2b3c4d, tests pass", ["1a2b3c4d"]),
        ("R2 @30eb5a2 (eng1 52ddb22 merged)", ["30eb5a2"]),
        ("off main @395a1a2; work @abc1234", ["abc1234"]),
        ("base @1e2dd2e, from main@395a1a2", []),
        ("done in 664c06e", []),  # bare hex is never read
        ("waiting on 52ddb22 before I start", []),
        ("blocked until 52ddb22 lands", []),
        ("CHANGES: the bug is in 52ddb22", []),
        ("repro at 52ddb22, after 52ddb22", []),
        ("token budget 2000000 used", []),
        ("see @eng1, @everyone, 2026-11-27", []),
        (
            "eng-b @febfbaf",
            ["febfbaf"],
        ),  # all letters is still a commit id (it was dropped: an intermittent miss)
    ):
        assert hygiene.shas_in(note) == want, note
    assert hygiene.shas_in("done", "2047c70") == ["2047c70"]
    messages = ["Merge x\n\ncard: 01M8DTMNG0K4W45V976S3RGDTG\nCard:01M8E160J3DX7TY9BSSZM65Z7B"]
    assert len(hygiene.trailer_ids(messages)) == 2
    assert (
        hygiene.trailer_ids(["fix: the card: 01M8DTMNG0K4W45V976S3RGDTG is not on its own line"])
        == []
    )


class Repo:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.mkdir()
        self("init", "-q", "-b", "main")
        self.commit("start")

    def __call__(self, *args: str) -> str:
        out = subprocess.run(
            ["git", "-C", str(self.path), "-c", "user.name=a", "-c", "user.email=a@b", *args],
            check=True, capture_output=True, text=True,
        )  # fmt: skip
        return out.stdout.strip()

    def commit(self, message: str) -> str:
        self("commit", "-q", "--allow-empty", "-m", message)
        return self("rev-parse", "HEAD")

    def branch_with_work(self, name: str) -> str:
        self("checkout", "-q", "-b", name, "main")
        sha = self.commit(f"work on {name}")  # names no card, as real commits do
        self("checkout", "-q", "main")
        return sha

    def merge(self, name: str, message: str = "") -> tuple[str, str]:
        old = self("rev-parse", "HEAD")
        self("merge", "-q", "--no-ff", "-m", message or f"Merge {name}", name)
        return old, self("rev-parse", "HEAD")


async def run_cli(hub: Any, repo: Repo, event: str, old: str, new: str) -> str:
    path = (await hub.db.fetchone("PRAGMA database_list"))["file"]
    p = subprocess.run(
        [sys.executable, "-m", "hub", "pipeline-refs", event, "--repo", str(repo.path), "--range",
         f"{old}..{new}", "--db", path],
        cwd=ROOT, capture_output=True, text=True, timeout=60, check=False,
    )  # fmt: skip
    assert p.returncode == 0, p.stderr
    return p.stdout


async def say(t: Any, tid: str, stage: str, note: str, who: str = E1) -> None:
    r = await t.call(who.removeprefix("kg2-").replace("engineer-1", "e1").replace("engineer-2", "e2").replace("lead-1", "lead"),
                     "PUT", f"/v1/tasks/{tid}/stage", json={"stage": stage, "note": note})  # fmt: skip
    assert r.status_code == 200, r.text


async def test_a_handed_in_card_follows_its_commit_to_main_and_to_production(hub, tmp_path):
    repo = Repo(tmp_path / "repo")
    t = await make_team(hub, home_dir=str(repo.path))
    base = repo("rev-parse", "HEAD")
    work = repo.branch_with_work("eng-a")
    other = repo.branch_with_work("eng-b")
    done = await card(t, "joiners")
    await say(t, done, "review", f"eng-a off main @{base[:7]}, work @{work[:7]}")
    waiting = await card(t, "still on its branch", E2)
    await say(t, waiting, "review", f"eng-b @{other[:7]}", E2)
    # a sha only MENTIONED never counts: not while working, not by someone else's hand-in, not as bare hex
    working = await card(t, "waiting on it", E2)
    r = await t.call("e2", "POST", f"/v1/tasks/{working}/block",
                     json={"on_kind": "agent", "on_id": E1, "reason": f"waiting on @{work[:7]}"})  # fmt: skip
    assert r.status_code == 200, r.text
    await t.call(
        "e2", "POST", f"/v1/tasks/{working}/unblock", json={"note": f"@{work[:7]} is in, starting"}
    )
    by_lead = await card(t, "the lead moved it")
    await say(t, by_lead, "review", f"eng-a @{work[:7]}", LEAD)
    bare = await card(t, "bare hex", E2)
    await say(t, bare, "review", f"waiting on {work[:7]}", E2)
    redo = await card(t, "sent back", E2)
    await say(t, redo, "review", f"first try @{work[:7]}", E2)
    await say(t, redo, "in_progress", f"CHANGES: the bug is in @{work[:7]}", LEAD)
    others = [working, by_lead, bare, redo]
    before = [await state_of(hub, i) for i in others]

    old, new = repo.merge("eng-a")
    out = await run_cli(hub, repo, "merged", old, new)
    assert f"marked merged: {done}" in out and "0 card(s) moved" in out, (
        out,
        work[:7],
        base[:7],
        other[:7],
    )
    assert await state_of(hub, done) == "review"
    assert "marked" not in await run_cli(hub, repo, "merged", old, new)  # said once
    out = await run_cli(hub, repo, "deployed", base, new)
    assert f"1 card(s) moved {done}" in out and await state_of(hub, done) == "completed"
    assert [await state_of(hub, i) for i in others] == before
    assert await state_of(hub, waiting) == "review"

    old, new = repo.merge("eng-b")
    await run_cli(hub, repo, "deployed", old, new)
    assert await state_of(hub, waiting) == "completed"


async def test_another_team_s_card_that_names_this_repo_s_commit_stays(hub, tmp_path):
    repo = Repo(tmp_path / "repo")
    t = await make_team(hub)  # its home folder is not this repo
    work = repo.branch_with_work("eng-a")
    theirs = await card(t, "quotes our sha")
    await say(t, theirs, "review", f"eng-a @{work[:7]}")
    old, new = repo.merge("eng-a")
    assert "0 card(s) moved" in await run_cli(hub, repo, "deployed", old, new)
    assert await state_of(hub, theirs) == "review"


async def test_a_merge_message_names_its_card_with_a_trailer(hub, tmp_path):
    repo = Repo(tmp_path / "repo")
    t = await make_team(hub)
    named = await card(t, "never started", to="backlog")
    quiet = await card(t, "not named", E2, "backlog")
    repo.branch_with_work("eng-c")
    old, new = repo.merge("eng-c", f"Merge eng-c\n\nreviewed\ncard: {named}")
    out = await run_cli(hub, repo, "merged", old, new)
    assert f"1 card(s) moved {named}" in out
    assert [await state_of(hub, named), await state_of(hub, quiet)] == ["review", "submitted"]


async def test_a_progress_note_keeps_a_long_card_fresh_and_rings_nobody(hub):
    """SMALL-3: same state with a note is news on the card, not a state change; without a note it is refused as before."""
    t = await make_team(hub)
    await t.call("owner", "PATCH", "/v1/teams/kg2", json={"status": "running"})
    tid, rev = await card(t, "long job"), await card(t, "handed in", to="review")
    old = (datetime.now(UTC) - timedelta(hours=3)).isoformat().replace("+00:00", "Z")

    async def age() -> None:
        async with hub.db.write() as c:
            await c.execute("UPDATE tasks SET updated_at=? WHERE message_id=?", (old, tid))
            await c.execute(
                "INSERT OR REPLACE INTO audit_log(id, at, agent_id, action) VALUES ('act1', ?, ?, 'message.send')",
                (datetime.now(UTC).isoformat().replace("+00:00", "Z"), E1),
            )

    async def counts() -> tuple[int, str]:
        n = await hub.db.fetchone("SELECT COUNT(*) AS n FROM messages")
        u = await hub.db.fetchone("SELECT updated_at FROM tasks WHERE message_id=?", (tid,))
        return n["n"], u["updated_at"]

    await age()
    before = (await counts())[0]
    for who, body in (("e1", {"state": "working"}), ("e1", {"state": "working", "note": "  "})):
        assert (await t.call(who, "PUT", f"/v1/tasks/{tid}", json=body)).status_code == 409
    not_theirs = await t.call(
        "e2", "PUT", f"/v1/tasks/{tid}", json={"state": "working", "note": "me"}
    )
    assert not_theirs.status_code in (403, 404)
    assert (await counts())[1] == old
    r = await t.call(
        "e1", "PUT", f"/v1/tasks/{tid}", json={"state": "working", "note": "half done"}
    )
    assert r.status_code == 200 and r.json()["noted"], r.text
    n, at = await counts()
    assert n == before and at > old and await state_of(hub, tid) == "working"
    assert await hygiene.sweep(hub.db, hub.app.state) == []
    # the same through the board's move: same stage with a note records it; without one nothing happens
    await age()
    r = await t.call("e1", "PUT", f"/v1/tasks/{tid}/stage", json={"stage": "in_progress"})
    assert r.status_code == 200 and (await counts())[1] == old
    r = await t.call(
        "e1", "PUT", f"/v1/tasks/{tid}/stage", json={"stage": "in_progress", "note": "tests next"}
    )
    assert r.status_code == 200 and r.json()["stage"] == "in_progress", r.text
    n, at = await counts()
    assert n == before and at > old
    r = await t.call(
        "e1", "PUT", f"/v1/tasks/{rev}/stage", json={"stage": "review", "note": "waiting on eng1"}
    )
    assert (
        r.status_code == 200
        and await state_of(hub, rev) == "review"
        and (await counts())[0] == before
    )
    login_page = await login(hub)
    popup = (await login_page.get(f"/dashboard/work/tasks/{tid}")).text
    assert "tests next" in popup, popup[:300]


async def test_a_callers_check_runs_before_a_progress_note(hub):
    """needs-you's precondition holds for the note path too: refused means nothing is recorded and the clock stands."""
    t = await make_team(hub)
    tid = await card(t, "bound")
    before = await hub.db.fetchone("SELECT updated_at FROM tasks WHERE message_id=?", (tid,))

    async def refuse(c: Any) -> None:
        raise HubError(409, "changed since you saw it")

    ctx = AuthContext(
        agent_id=E1, kind="claude_code", tier="local", lifecycle="permanent", parent_id=None,
        scopes=frozenset({"hub:tasks", "hub:read", "hub:send"}), token_id="t",
    )  # fmt: skip
    state = hub.app.state
    for go in (
        lambda: dtasks.update_task(
            hub.db, ctx, tid, "working", "n", None, get_limits(state), state.notifier, check=refuse
        ),
        lambda: pipeline.move_task(hub.db, state, ctx, tid, "in_progress", "n", check=refuse),
    ):
        with pytest.raises(HubError, match="changed since"):
            await go()
    after = await hub.db.fetchone("SELECT updated_at FROM tasks WHERE message_id=?", (tid,))
    assert after["updated_at"] == before["updated_at"]
    assert await hub.db.fetchone("SELECT 1 FROM audit_log WHERE action='task.note'") is None


async def test_a_move_with_a_note_that_is_not_text_is_refused_not_a_crash(hub):
    """The REST body is free JSON: a number, list or object as `note` is 422 and records nothing, same stage or not."""
    t = await make_team(hub)
    tid = await card(t, "long job")
    before = await hub.db.fetchone("SELECT updated_at FROM tasks WHERE message_id=?", (tid,))
    for stage in ("in_progress", "review"):
        for note in (5, ["a"], {"a": 1}, True, 0):
            r = await t.call(
                "e1", "PUT", f"/v1/tasks/{tid}/stage", json={"stage": stage, "note": note}
            )
            assert r.status_code == 422, (stage, note, r.status_code, r.text)
    after = await hub.db.fetchone("SELECT updated_at FROM tasks WHERE message_id=?", (tid,))
    assert after["updated_at"] == before["updated_at"] and await state_of(hub, tid) == "working"
