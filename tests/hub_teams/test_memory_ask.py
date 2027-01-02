"""MEMORY-ASK: memory holds the test queue, and the right owner is asked. Made-up names and sizes; nothing is ever ended."""

from __future__ import annotations

import json
import os

import pytest

from hub_teams import jobs


class World:
    def __init__(self, tmp_path, monkeypatch) -> None:
        self.jobs, self.teams = tmp_path / "jobs", tmp_path / "teams-state"
        (self.teams / "teams").mkdir(parents=True)
        self.jobs.mkdir()
        monkeypatch.setenv("AGENT_JOBS_DIR", str(self.jobs))
        monkeypatch.setenv("TEAMS_STATE_DIR", str(self.teams))
        monkeypatch.setenv("AGENT_TEAM_AGENT", "waiter")
        monkeypatch.delenv("RESOURCES_SWITCH_APPROVERS", raising=False)
        monkeypatch.delenv("AGENT_JOBS_MEMORY_HOLD_S", raising=False)
        self.now = 1_000_000.0
        monkeypatch.setattr(jobs, "clock", lambda: self.now)
        self.sent: list[tuple[str, str]] = []
        monkeypatch.setattr(jobs, "_hub_dm", lambda to, text: self.sent.append((to, text)) or 200)
        self.running: dict[str, list[dict]] = {}
        monkeypatch.setattr(jobs, "_running", lambda pool: self.running.get(pool, []))
        self.sizes: dict[int, int] = {}
        monkeypatch.setattr(jobs, "tree_memory_mb", lambda pid, naming="": self.sizes[pid])
        self.team("one", "lead", "lead", "waiter", "tester", "jarvis-helper")

    def team(self, slug: str, lead: str, *members: str) -> None:
        rows = [{"agent_id": m, "parent": None if m == lead else lead} for m in members]
        (self.teams / "teams" / f"{slug}.json").write_text(json.dumps({"spec": {"members": rows}}))

    def job(self, pool: str, who: str, mb: int, what: str = "uv run pytest") -> None:
        pid = 100 + len(self.sizes)
        self.sizes[pid] = mb
        lane = "drill" if pool == jobs.DRILL else "test"
        self.running.setdefault(pool, []).append({"who": who, "pid": pid, "lane": lane, "what": what})  # fmt: skip

    def resources(self, **doc) -> None:
        path = self.teams / "resources.json"
        path.write_text(json.dumps({"v": 1, **doc}))
        os.utime(path, (self.now, self.now))

    def lines(self) -> list[str]:
        path = self.jobs / "door.jsonl"
        got = path.read_text().splitlines() if path.exists() else []
        return [d["would_say"] for x in got if "would_say" in (d := json.loads(x))]

    def on(self) -> None:
        (self.jobs / jobs.ASK_FILE).touch()


@pytest.fixture
def w(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def test_under_five_minutes_nobody_is_asked(w):
    w.on()
    w.job(jobs.DRILL, "tester", 900)
    jobs.ask_memory(w.now - 299)
    assert w.sent == [] and w.lines() == []


def test_switched_off_it_only_says_what_it_would_do_once_an_hour(w):
    w.job(jobs.HEAVY, "lead", 200)
    w.job(jobs.DRILL, "tester", 650)
    jobs.ask_memory(w.now - 360)
    jobs.ask_memory(w.now - 360)
    assert w.sent == []
    assert w.lines() == ["would ask tester because its drill holds about 0.6 GB, the most of what can stop (memory has held the queue for 6 min)"]  # fmt: skip
    did = json.loads((w.teams / "did.jsonl").read_text())
    assert did["practice"] is True and did["what"].startswith("would ask tester")
    w.now += jobs.ASK_AGAIN_S
    jobs.ask_memory(w.now - 360)
    assert len(w.lines()) == 2


def test_on_the_owner_is_asked_and_both_leads_hear_one_line(w):
    w.job(jobs.DRILL, "tester", 650, what="python -m scripts.breakit one two")
    jobs.ask_memory(w.now - 360)  # practice does not use up the hour of the real one
    w.on()
    jobs.ask_memory(w.now - 360)
    jobs.ask_memory(w.now - 360)
    assert [to for to, _ in w.sent] == ["tester", "lead", "agent-hub-2-lead-1"]
    assert "`python -m scripts.breakit one two`" in w.sent[0][1]
    assert "Nothing is stopped." in w.sent[0][1]
    assert all("\n" not in text for _, text in w.sent)


def test_ayman_jarvis_a_release_and_a_small_job_are_never_picked(w):
    w.on()
    w.job(jobs.HEAVY, "aymanmohammed", 4000)  # no member: his own terminal
    w.job(jobs.HEAVY, "jarvis-helper", 3000)
    w.job("deploy", "tester", 2000)
    w.job(jobs.HEAVY, "tester", jobs.WORTH_STOPPING_MB - 1)
    w.resources(owners=[{"owner": "Docker", "kind": "system", "bytes": 2 * 2**30}])
    jobs.ask_memory(w.now - 360)
    assert [to for to, _ in w.sent] == ["lead", "agent-hub-2-lead-1"]
    assert "no running test or drill can be stopped; the largest load is Docker (2.0 GB)" in w.sent[0][1]  # fmt: skip


def test_a_release_s_full_check_and_an_urgent_job_are_never_picked(w):
    w.on()
    w.job(jobs.HEAVY, "lead", 2900, what="make check")  # the commit somebody holds the turn to ship
    w.job(jobs.HEAVY, "waiter", 2800, what="make check")  # started with the card the lead marked
    w.job(jobs.HEAVY, "tester", 2700, what="a fix in a hurry")
    w.job(jobs.DRILL, "tester", 550)
    held, marked, urgent = w.running[jobs.HEAVY]
    held |= {"turn": "abc", "sha": "0123456789"}
    (w.jobs / "turn-abc.json").write_text(json.dumps({"holder": {"sha": "0123456", "until": w.now + 60}}))  # fmt: skip
    marked["card"] = "CARD"
    line = {"at": w.now, "cards": {"CARD": {"team": "one"}}, "branches": {}, "members": {}}
    (w.jobs / jobs.LINE_FILE).write_text(json.dumps(line))
    (w.jobs / jobs.MARK_FILE).write_text(json.dumps({"one": {"card": "CARD", "at": w.now}}))
    urgent["urgent"] = True
    assert [(j["who"], j["lane"]) for j in jobs.stoppable_jobs()] == [("tester", "drill")]


def test_nobody_writes_to_themselves(w, capsys):
    w.on()
    w.job(jobs.HEAVY, "waiter", 500)
    jobs.ask_memory(w.now - 360)
    assert [to for to, _ in w.sent] == ["lead", "agent-hub-2-lead-1"]
    assert "Your test holds about 0.5 GB" in capsys.readouterr().err


def test_what_was_left_running_for_a_day_is_asked_about_once_a_day(w):
    w.on()
    old = {"id": "11+1", "what": "headless test browser", "owner": "tester", "age_s": 90_000}
    w.resources(leftovers=[
        old,
        {"id": "12+1", "what": "browser with a test profile, with a window", "owner": "unknown", "age_s": 90_000},
        {"id": "13+1", "what": "program left running (node)", "owner": "tester", "age_s": 3600},
        {"id": "14+1", "what": "program left running (node)", "owner": "jarvis-helper", "age_s": 90_000},
    ])  # fmt: skip
    jobs.ask_left()
    jobs.ask_left()
    assert [to for to, _ in w.sent] == ["tester"]
    assert "[11+1]" in w.sent[0][1] and "13+1" not in w.sent[0][1]
    assert "agent-job stays <id> +12h" in w.sent[0][1]


def test_one_marked_to_stay_is_left_alone_until_then(w):
    w.on()
    w.team("two", "boss", "boss", "hand")
    left = {"id": "21+1", "what": "headless test browser", "owner": "two", "age_s": 90_000}
    w.resources(leftovers=[left])
    assert jobs.main(["stays", "21+1", "+12h"]) == 0
    jobs.ask_left()
    assert w.sent == []
    w.now += 13 * 3600
    w.resources(leftovers=[left])
    jobs.ask_left()
    assert [to for to, _ in w.sent] == ["boss"]  # a team folder's leftover goes to its lead
    assert jobs.main(["stays", "21+1", "soon"]) == 2


def test_the_oldest_wait_reports_that_memory_holds_the_head(w, monkeypatch):
    queue = w.jobs / "heavy.queue"
    queue.mkdir()
    for name, since, why in (("1", w.now - 900, "waiting in line"), ("2", w.now - 100, "holding: memory pressure is warn")):  # fmt: skip
        (queue / name).write_text(
            json.dumps({"who": name, "lane": "test", "since": since, "why": why})
        )
    monkeypatch.setattr(jobs, "_queue", lambda pool: sorted(queue.iterdir()) if pool == jobs.HEAVY else [])  # fmt: skip
    got = jobs.oldest_wait()
    assert got is not None
    assert got["who"] == "1" and got["why"] == "holding: memory pressure is warn"


def test_a_process_that_names_a_folder_counts_with_the_tree(tmp_path):
    import subprocess
    import sys

    marker = str(tmp_path / "drill-copy")
    code = "import time; x = bytearray(60 * 1024 * 1024); print('up', flush=True); time.sleep(30)"
    tree = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, start_new_session=True)  # fmt: skip
    aside = subprocess.Popen([sys.executable, "-c", code, marker], stdout=subprocess.PIPE, start_new_session=True)  # fmt: skip
    try:
        for p in (tree, aside):
            assert p.stdout and p.stdout.readline()
        assert jobs.tree_memory_mb(tree.pid) < 100 < jobs.tree_memory_mb(tree.pid, marker)
    finally:
        for p in (tree, aside):
            p.kill()
            p.wait()


def test_a_job_folder_of_its_own_never_looks_at_this_machine_s_teams(tmp_path, monkeypatch):
    monkeypatch.delenv("TEAMS_STATE_DIR", raising=False)
    monkeypatch.setenv("AGENT_JOBS_DIR", str(tmp_path))
    assert jobs._state_of_teams() == tmp_path / "teams-state"
    assert jobs._teams() == {} and jobs._resources() == {}
