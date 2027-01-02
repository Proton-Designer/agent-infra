"""RM-3 on the copy: a member whose session has grown is started again by the copy's own supervisor, and the next message is
answered in the same conversation. The `claude` is a stand-in: new, it holds HOLDS_MB; resumed, next to nothing. It reads its
inbox when it is rung and writes down every message with the conversation it read it in."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

from hub_teams.resources import control, renew
from scripts.breakit import copy, rows_node, team
from scripts.breakit.rows import GREEN, RED, Result, row

HOLDS_MB, GROWN_MB = 160, 100
STANDIN = """#!__PYTHON__
import json, os, subprocess, sys, time, urllib.request
from datetime import datetime, timezone
from pathlib import Path

state = Path(__STATE__)
agent = os.environ.get("AGENT_TEAM_AGENT", "none")
args = sys.argv[1:]
mode = "resume" if "--resume" in args else "start"
sid = args[args.index("--resume" if mode == "resume" else "--session-id") + 1]
held = os.urandom(__HOLDS__ << 20) if mode == "start" and "-engineer-" in agent else b""


def note(name, **line):
    with open(state / name, "a") as f:
        f.write(json.dumps({"agent": agent, "sid": sid, "at": time.time(), **line}) + "\\n")


talk = Path.home() / ".claude" / "projects" / "drill" / (sid + ".jsonl")
talk.parent.mkdir(parents=True, exist_ok=True)
if not talk.exists():  # its last word was 20 minutes ago
    at = datetime.fromtimestamp(time.time() - 1200, timezone.utc).isoformat().replace("+00:00", "Z")
    talk.write_text(json.dumps({"type": "assistant", "timestamp": at, "message": {"content": []}}) + "\\n")


def call(path, body=None):
    token = (Path(__TOKENS__) / agent).read_text().strip()
    req = urllib.request.Request(
        "http://127.0.0.1:__PORT__" + path, data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=20) as got:
        return json.load(got)


def read():
    end = time.time() + 40
    while time.time() < end:
        try:
            got = call("/v1/inbox?limit=100")
            if not got.get("messages"):
                return
            for m in got["messages"]:
                note("read.jsonl", id=m["id"])
            call("/v1/inbox/read", {"up_to_seq": got["next_since"]})
        except OSError:
            time.sleep(1)


def box():
    sys.stdout.write("\\033[2J\\033[Hstand-in for claude\\n\\n\\u276f \\n  ? for shortcuts\\n")
    sys.stdout.flush()


# as the member's own SessionStart does: where its rings go from now on (a new start is a new pane)
if hook := os.environ.get("AGENT_TEAM_DIR"):
    subprocess.run(["python3", hook + "/bin/hub_hook.py", "member-wake"], text=True, capture_output=True, timeout=30,
                   input=json.dumps({"session_id": sid, "cwd": os.getcwd()}))
read()  # a new team's welcome: done with before it says it is there
note("starts.jsonl", mode=mode)
box()
for typed in sys.stdin:
    if "read_inbox" in typed:
        read()
    box()
"""


def _lines(path: Path) -> list[dict]:
    try:
        return [json.loads(x) for x in path.read_text().splitlines()]
    except FileNotFoundError:
        return []


def _renew(c: copy.Copy, r: Result, name: str, **plant: str) -> None:
    state, teams = c.root / "state" / name, c.root / "state" / "teams"
    state.mkdir(parents=True, exist_ok=True)
    claude = c.root / "bin" / name / "claude"
    claude.parent.mkdir(parents=True, exist_ok=True)
    text = STANDIN
    for key, value in (("PYTHON", sys.executable), ("STATE", repr(str(state))), ("HOLDS", str(HOLDS_MB)),
                       ("TOKENS", repr(str(c.data / "member-tokens"))), ("PORT", str(copy.HUB_PORT))):  # fmt: skip
        text = text.replace(f"__{key}__", value)
    claude.write_text(text)
    claude.chmod(0o755)
    rows_node.ensure(c)  # it types the ring
    team.supervisor(c)  # its identity
    c.stop_job("team-supervisor")
    env = team.supervisor_env(c, DRILL_REFRESH_MB=str(GROWN_MB), **plant) | {"TEAM_CLAUDE": str(claude)}  # fmt: skip
    (teams / renew.STATE).unlink(
        missing_ok=True
    )  # the row before this one had its turn: one in 10 minutes
    c.start_job("team-supervisor", [sys.executable, "-m", "scripts.breakit.supervise"], env)
    engineer, lead = f"{name}-engineer-1", f"{name}-lead-1"
    starts, read = state / "starts.jsonl", state / "read.jsonl"

    def mine() -> list[dict]:
        return [x for x in _lines(starts) if x["agent"] == engineer]

    try:
        team.create(c, name, f"Drill {name}")
        if copy.wait_for(lambda: bool(mine()), 480, 2) is None:
            raise RuntimeError(f"the drill team did not come up: {team.run_states(c, name)[-3:]}")
        if pid := team.server_pid(c):
            c.ledger.process(pid, "tmux server")
        c.note_family("team-supervisor")
        sid = mine()[0]["sid"]
        time.sleep(75)  # a full look with nothing switched on
        before = len(mine())
        for who in control.APPROVERS.split(","):
            control.switch(teams, "refresh", who, True)
        control.join(teams, "refresh", name, lead, lead, True)
        t0 = time.time()
        took = copy.wait_for(lambda: len(mine()) > before, 300, 1)
        r.detected = f"off: {before} start(s); on: " + (f"closed and opened after {took:.0f} s" if took is not None else "not within 300 s")  # fmt: skip
        mid = team._post(c, f"/v1/dm/{engineer}/messages", {"body": "drill: are you there"})["id"]  # noqa: SLF001

        def answered() -> dict | None:
            return next((x for x in _lines(read) if x["id"] == mid), None)

        copy.wait_for(lambda: answered() is not None, 180, 1)
        got = answered()
        same = got is not None and got["sid"] == sid
        where = "the same conversation" if same else "ANOTHER conversation"
        r.recovered = f"next message read in {where}" if got else "the next message was not read"

        def said() -> str:
            return next((str(x["what"]) for x in _lines(teams / "did.jsonl") if x.get("practice") is False and engineer in str(x["what"])), "")  # fmt: skip

        copy.wait_for(lambda: bool(said()), 240, 2)
        again = len(mine()) - before
        r.says = f"{said() or 'nothing written'}; {again} new start(s) in {time.time() - t0:.0f} s"
        right = before == 1 and again == 1 and same and "same conversation" in said()
        r.colour = GREEN if right else RED
    finally:
        for who in control.APPROVERS.split(","):
            control.switch(teams, "refresh", who, False)
        c.stop_job("team-supervisor")
        team.start_supervisor(c)  # as the other rows know it


@row("member-refresh", "memory / swap", "a member's session has grown: started again when quiet, the next message answered in the same conversation")  # fmt: skip
def member_refresh(c: copy.Copy, r: Result) -> None:
    _renew(c, r, "renewdrill")


@row("planted-refresh", "planted check", "the same, but it comes back in a new conversation: this row must turn red")  # fmt: skip
def planted(c: copy.Copy, r: Result) -> None:
    _renew(c, r, "renewlost", DRILL_NEW_SESSION="1")
