"""RM-3 in practice: a grown session is offered a restart only when nothing at all holds it; each thing that does is tested."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from hub_teams.resources import owners, refresh

MB = refresh.MB
NOW = datetime(2027, 1, 1, 12, tzinfo=UTC).timestamp()
IDLE = "⏺ Done.\n\n──────────\n❯ \n──────────\n  ⏵⏵ auto mode on (shift+tab to cycle)\n"
BUSY = IDLE.replace("shift+tab to cycle", "esc to interrupt")
COMPACTING = "· Compacting conversation… (58s · ↓ 5.4k tokens)\n" + BUSY
TYPED = IDLE.replace("❯ \n", "❯ half a sentence\n")
DIALOG = " Do you want to proceed?\n ❯ 1. Yes\n   2. No\n\n Esc to cancel\n"


def proc(pid: int, ppid: int, command: str, size: int = 10 * MB) -> owners.Proc:
    return owners.Proc(pid, ppid, pid, 9 * 86400.0, 1.0, command, command.split()[0], size)


CLAUDE = proc(100, 1, "/opt/bin/claude --session-id x", 530 * MB)
HELPER = proc(101, 100, "/opt/bin/python3 hub_proxy.py")


def record(kind: str, ago: float, *blocks: dict[str, Any]) -> str:
    at = datetime.fromtimestamp(NOW - ago, UTC).isoformat().replace("+00:00", "Z")
    return json.dumps({"type": kind, "timestamp": at, "message": {"content": list(blocks)}})


def tool(name: str, **args: Any) -> dict[str, Any]:
    return {"type": "tool_use", "name": name, "input": args}


def conversation(tmp_path: Path, *lines: str) -> Path:
    path = tmp_path / "abc.jsonl"
    path.write_text("".join(f"{x}\n" for x in lines) + '{"half')
    return path


def member(tmp_path: Path, **kw: Any) -> refresh.Candidate:
    got = {"agent": "eng1", "session": "team-a", "window": "engineer-1", "pid": 100, "bytes": 530 * MB,
           "age_s": 9 * 86400.0, "member_dir": tmp_path, "spec_sid": ""} | kw  # fmt: skip
    return refresh.Candidate(**got)


def why(tmp_path: Path, screen: str = IDLE, procs: Any = (CLAUDE, HELPER), jobs: Any = (), lines: Any = None) -> list[str]:  # fmt: skip
    talk = conversation(tmp_path, *(lines if lines is not None else [record("assistant", 3600)]))
    return refresh.awake(member(tmp_path), screen, list(procs), set(jobs), talk, NOW)


def test_a_quiet_session_with_its_helpers_is_not_held(tmp_path):
    assert why(tmp_path) == []


@pytest.mark.parametrize(
    "screen,said",
    [
        ("", "window"),
        (BUSY, "turn is running"),
        (COMPACTING, "compacting"),
        (TYPED, "typed"),
        (DIALOG, "question"),
    ],
)
def test_the_screen_holds_it(tmp_path, screen, said):
    got = why(tmp_path, screen=screen)
    assert len(got) == 1 and said in got[0]


def test_an_empty_box_over_a_footer_with_a_shell_is_not_called_typed(tmp_path):
    shell = IDLE.replace("(shift+tab to cycle)", "· 1 shell · ↓ to manage")
    got = why(tmp_path, screen=shell)
    assert got == ["its screen is not a plain empty prompt"]  # held, and not for a wrong reason
    assert "typed" in why(tmp_path, screen=shell.replace("❯ \n", "❯ half\n"))[0]


def test_a_command_a_job_or_a_timer_holds_it(tmp_path):
    shell = proc(
        102, 101, "/bin/zsh -c source /x/.claude/shell-snapshots/snapshot-zsh-1.sh && sleep 600"
    )
    assert "command" in why(tmp_path, procs=(CLAUDE, HELPER, shell))[0]
    assert "job" in why(tmp_path, jobs=("eng1",))[0] and why(tmp_path, jobs=("eng2",)) == []
    wake = record("assistant", 1000, tool("ScheduleWakeup", delaySeconds=3600))
    assert "timer" in why(tmp_path, lines=[wake])[0]
    assert (
        why(tmp_path, lines=[record("assistant", 9000, tool("ScheduleWakeup", delaySeconds=600))])
        == []
    )
    stopped = [wake, record("assistant", 950, tool("ScheduleWakeup", stop=True))]
    assert why(tmp_path, lines=stopped) == []
    made = record("assistant", 5000, tool("CronCreate", cron="0 * * * *"))
    assert "timer" in why(tmp_path, lines=[made])[0]
    assert why(tmp_path, lines=[made, record("assistant", 4000, tool("CronDelete", id="1"))]) == []


def called(ident: str, name: str, ago: float, **args: Any) -> str:
    return record("assistant", ago, tool(name, **args) | {"id": ident})


def answered(ident: str, ago: float, told: Any = None, error: bool = False) -> str:
    block = {"type": "tool_result", "tool_use_id": ident, "content": "…", "is_error": error}
    row = json.loads(record("user", ago, block))
    return json.dumps(row | ({"toolUseResult": told} if told else {}))


def cron(ident: str, ago: float, due_ago: float | None, job: str = "0a1b2c3d") -> list[str]:
    """A CronCreate with its answer: a one-shot that fires `due_ago` seconds before NOW, or a repeating job (None)."""
    told: dict[str, Any] = {"id": job, "recurring": due_ago is None}
    if due_ago is not None:
        told["nextFireAt"] = int((NOW - due_ago) * 1000)
    args = {"cron": "7 3 1 1 *", "recurring": due_ago is None}
    return [called(ident, "CronCreate", ago, **args), answered(ident, ago, told)]


def timer(tmp_path: Path, *lines: str, started_ago: float = 9 * 86400.0) -> bool:
    return refresh.timer_set(conversation(tmp_path, *lines), NOW, NOW - started_ago)


def test_a_one_shot_counts_until_its_time_is_past(tmp_path):
    late = refresh.LATE_S
    assert timer(tmp_path, *cron("t1", 7200, -3600))  # not due yet
    assert timer(tmp_path, *cron("t1", 7200, late - 30))  # just due: it may not have fired yet
    assert not timer(tmp_path, *cron("t1", 7200, late + 30))  # fired: it deleted itself
    # its time cannot be told (no answer, or an answer without one): still set
    assert timer(tmp_path, called("t1", "CronCreate", 90000, cron="7 3 1 1 *", recurring=False))
    told = {"id": "0a1b2c3d", "recurring": False}
    unknown = called("t1", "CronCreate", 90000, cron="7 3 1 1 *", recurring=False)
    assert timer(tmp_path, unknown, answered("t1", 90000, told))
    # one that was never made does not count
    refused = called("t1", "CronCreate", 90, cron="bad", recurring=False)
    assert not timer(tmp_path, refused, answered("t1", 90, error=True))


def test_a_repeating_job_counts_until_removed_or_expired_also_across_a_restart(tmp_path):
    made = cron("t1", 5 * 86400, None)
    assert timer(tmp_path, *made)
    assert timer(tmp_path, *made, started_ago=60)  # `--resume` brings it back
    assert not timer(tmp_path, *cron("t1", 32 * 86400, None))  # expired
    gone = [called("t2", "CronDelete", 60, id="0a1b2c3d"), answered("t2", 60, {"id": "0a1b2c3d"})]
    assert not timer(tmp_path, *made, *gone)
    # the removal names the other job: this one stays; a removal that failed removes nothing
    both = [*made, *cron("t3", 4000, None, job="ffffffff"), *gone]
    assert timer(tmp_path, *both)
    failed = [called("t2", "CronDelete", 60, id="0a1b2c3d"), answered("t2", 60, error=True)]
    assert timer(tmp_path, *made, *failed)


def test_a_wake_up_set_before_the_last_start_is_gone(tmp_path):
    wake = called("t1", "ScheduleWakeup", 1000, delaySeconds=3600)
    assert timer(tmp_path, wake, started_ago=2000)
    assert not timer(tmp_path, wake, started_ago=500)  # a resume does not bring a wake-up back
    assert refresh.timer_set(tmp_path / "abc.jsonl", NOW)  # the start not known: still set
    # the turn it fires in may be a little late: it counts a while past its time
    assert timer(tmp_path, called("t1", "ScheduleWakeup", 700, delaySeconds=600))
    assert not timer(tmp_path, called("t1", "ScheduleWakeup", 1300, delaySeconds=600))


def test_copies_of_a_request_are_not_counted(tmp_path):
    copy = json.dumps({"type": "api-request-blob", "message": '"CronCreate"'})
    block = tool("CronCreate", cron="0 * * * *") | {"id": "t1"}
    assert not timer(tmp_path, copy, record("api-request-blob", 60, block))


def test_an_unchanged_conversation_is_not_read_again(tmp_path):
    path = conversation(tmp_path, record("assistant", 5000, tool("CronCreate", cron="0 * * * *")))
    assert refresh.timer_set(path, NOW)
    st = path.stat()
    path.write_text(
        path.read_text().replace("CronCreate", "CronDelete")
    )  # same size, and the old stamp put back
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert refresh.timer_set(path, NOW)
    with path.open("a") as f:
        f.write("\n")
    assert not refresh.timer_set(path, NOW)


def test_a_conversation_that_moved_lately_or_is_not_there_holds_it(tmp_path):
    assert "15 minutes" in why(tmp_path, lines=[record("user", 100)])[0]
    assert (
        "15 minutes" in why(tmp_path, lines=[])[0]
    )  # nothing said at all: not known, so not quiet
    helpers = tmp_path / "abc" / "subagents"
    helpers.mkdir(parents=True)
    (helpers / "agent-1.jsonl").write_text("{}\n")
    os.utime(helpers / "agent-1.jsonl", (NOW - 60, NOW - 60))
    assert "15 minutes" in why(tmp_path)[0]
    assert "resumed" in refresh.awake(member(tmp_path), IDLE, [CLAUDE], set(), None, NOW)[0]


def test_a_queued_job_counts_only_while_its_process_lives(tmp_path):
    (tmp_path / "heavy.queue").mkdir()
    (tmp_path / "heavy.queue" / "1").write_text(json.dumps({"who": "eng1", "pid": os.getpid()}))
    (tmp_path / "heavy.holder").write_text(json.dumps({"who": "eng2", "pid": 99999999}))
    assert refresh.queued_jobs(tmp_path) == {"eng1"}
    assert not refresh.releasing(tmp_path)
    (tmp_path / "deploy.holder").write_text(json.dumps({"who": "lead", "pid": os.getpid()}))
    assert refresh.releasing(tmp_path)


def looker(tmp_path: Path, candidates: list[refresh.Candidate]) -> refresh.Refresh:
    r = refresh.Refresh(tmp_path, home=tmp_path)
    r.members = lambda state, procs: candidates
    r.screen = lambda s, w: IDLE
    r.jobs = lambda: set()
    r.releasing = lambda: False
    return r


def read(path: Path) -> list[dict[str, Any]]:
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


def test_the_practice_log_keeps_every_verdict_and_says_would_once_a_day(tmp_path):
    folder = tmp_path / ".claude-b" / "projects" / "p"
    folder.mkdir(parents=True)
    sid = "11111111-2222-3333-4444-555555555555"
    (folder / f"{sid}.jsonl").write_text(record("assistant", 3600) + "\n")
    small = member(tmp_path, agent="young", bytes=200 * MB)
    r = looker(tmp_path, [member(tmp_path, spec_sid=sid), small])
    for i in range(12):  # twelve minutes
        r.look(NOW + 60 * i, [CLAUDE, HELPER], {})
    log = read(tmp_path / refresh.LOG)
    assert [x["verdict"] for x in log] == ["quiet: would refresh"] * 2 and {
        x["who"] for x in log
    } == {"eng1"}
    did = read(tmp_path / "did.jsonl")
    assert len(did) == 1 and did[0]["practice"] is True and did[0]["freed"] == 355 * MB
    assert did[0]["what"] == "would refresh eng1: 530 MB after 9 days, same conversation"
    assert r.sizes == {"eng1": [530, 216], "young": [200, 216]}
    looker(tmp_path, [member(tmp_path, spec_sid=sid)]).look(
        NOW + 3600, [CLAUDE], {}
    )  # a restart of the program
    assert len(read(tmp_path / "did.jsonl")) == 1


def test_a_held_member_is_logged_with_why_and_not_offered(tmp_path):
    r = looker(tmp_path, [member(tmp_path)])  # no conversation to be found
    r.look(NOW, [CLAUDE], {})
    assert (
        "not found" in read(tmp_path / refresh.LOG)[0]["verdict"]
        and not (tmp_path / "did.jsonl").exists()
    )


def test_only_the_biggest_grown_service_and_never_during_a_release(tmp_path):
    procs = [proc(1, 0, "/x/python hub", 700 * MB), proc(2, 0, "/x/python brain", 900 * MB), proc(3, 0, "/x/neo4j", 5000 * MB),
             proc(4, 0, "/usr/libexec/fseventsd", 6000 * MB)]  # fmt: skip
    sys = owners.Who
    who = {
        1: sys("hub", "system", "launchd"),
        2: sys("brain-mcp", "system", "launchd"),
        3: sys("neo4j", "system", "program"),
    }
    r = looker(tmp_path, [])
    r.releasing = lambda: True
    r.look(NOW, procs, who)
    assert not [x for x in read(tmp_path / "did.jsonl") if "service" in x["what"]]
    r.releasing = lambda: False
    r.look(NOW + 60, procs, who)
    said = [x["what"] for x in read(tmp_path / "did.jsonl")]
    assert "would restart the brain-mcp service: 900 MB" in said and not any(
        "the hub " in s or "neo4j" in s for s in said
    )
    assert any("file watching holds 5 GB" in s for s in said)


@pytest.mark.guard
def test_nothing_in_it_can_restart_anything():
    source = Path(refresh.__file__).read_text()
    for word in (
        "os.kill",
        "restart_member",
        "kill-window",
        "kill-session",
        "send-keys",
        "bootout",
        "kickstart",
        "killall",
    ):
        assert word not in source


def test_the_hub_hears_of_every_member_with_its_codes_and_an_hour_of_quiet(tmp_path):
    folder = tmp_path / ".claude" / "projects" / "p"
    folder.mkdir(parents=True)
    sid = "11111111-2222-3333-4444-555555555555"
    (folder / f"{sid}.jsonl").write_text(record("assistant", 1800) + "\n")
    r = looker(tmp_path, [member(tmp_path, agent="small", bytes=200 * MB, spec_sid=sid)])
    r.look(NOW, [CLAUDE], {})
    assert r.facts == [{"agent": "small", "why": ["talk"], "quiet_s": 1800}]
    r.look(NOW + 1800, [CLAUDE], {})
    assert r.facts == [{"agent": "small", "why": [], "quiet_s": 3600}]
    r.jobs = lambda: {"small"}
    r.screen = lambda s, w: TYPED
    r.look(NOW + 1800, [CLAUDE], {})
    assert r.facts[0]["why"] == ["typed", "job"]
    r.members = lambda state, procs: []
    r.look(NOW + 1900, [CLAUDE], {})
    assert r.facts == []
