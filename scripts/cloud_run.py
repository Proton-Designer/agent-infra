#!/usr/bin/env python3
"""CLOUD-RUN (item 14): run a command on one pushed commit in a Claude cloud session, started from this machine; its report comes back
on a git branch. It takes test load off the Mini: a cloud session has a machine of its own.

  scripts/cloud_run.py start <commit> <topic> [--cmd "make check"] [--model sonnet]
  scripts/cloud_run.py list                      runs of the last day: running, reported or silent
  scripts/cloud_run.py result <topic>            the report (exit 0 = the command passed, 1 = it failed, 3 = no report yet)
  scripts/cloud_run.py ring <topic> "<text>"     one more message into that session

The session gets a fixed script (SCRIPT) and only starts it and waits: the script checks out the commit, runs the command, builds the
report from the log and pushes it to `claude/run-<topic>`, a branch with that one file. Nothing is checked out here to read it.
A report says what a cloud machine saw. It is information, never proof for a gate or a release: `make check` on the Mini is that.
It uses the plan of the Claude account this shell is signed in to; the machine itself costs nothing (docs/runbooks/cloud-run.md)."""

from __future__ import annotations

import argparse
import json
import os
import pty
import re
import select
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

MAX_RUNNING, MAX_STARTS_PER_HOUR = 3, 10
SILENT_AFTER_S = 2 * 3600  # no report by then: the session ended or lost its machine
KEEP_S = 7 * 86400
STARTED_IN_S = 60
SHA, TOPIC = re.compile(r"[0-9a-f]{40}"), re.compile(r"[a-z0-9][a-z0-9-]{1,39}")
SESSION = re.compile(r"session_[A-Za-z0-9]{10,60}")
STATE = Path(
    os.environ.get("CLOUD_RUN_STATE") or Path.home() / ".cache/agent-infra/cloud-runs.json"
)

SCRIPT = r"""#!/bin/bash
# cloud-run: made by scripts/cloud_run.py; run it as it is
SHA=__SHA__; TOPIC=__TOPIC__; CMD=__CMD__; LIMIT=__LIMIT__
export SHA TOPIC CMD UV_SYSTEM_CERTS=1
cd "$(git rev-parse --show-toplevel)" || exit 9
git fetch -q origin "$SHA" && git worktree add -q --detach /tmp/run "$SHA" && cd /tmp/run || exit 9
command -v uv >/dev/null || python3 -m pip install -q uv
s=$(date +%s)
{ uv sync --frozen && timeout "$LIMIT" bash -c "$CMD"; } > /tmp/run.log 2>&1
export CODE=$? SECS=$(( $(date +%s) - s )) TREE=$(git rev-parse "$SHA^{tree}")
rm -rf /tmp/report && mkdir /tmp/report
python3 - <<'PY'
import json, os, platform, re
log = re.sub(r"\x1b\[[0-9;]*m", "", open("/tmp/run.log", errors="replace").read()).splitlines()
json.dump({
    "topic": os.environ["TOPIC"], "sha": os.environ["SHA"], "tree": os.environ["TREE"], "command": os.environ["CMD"],
    "exit": int(os.environ["CODE"]), "seconds": int(os.environ["SECS"]), "machine": f"{platform.platform()} {os.cpu_count()} cpus",
    "counts": [x.strip("= ") for x in log if re.search(r"\d+ (passed|failed|error)", x) and " in " in x][-10:],
    "failed": sorted({x[:300] for x in log if re.match(r"(FAILED|ERROR) ", x)})[:200],
    "tail": [x[:300] for x in log[-40:]],
}, open("/tmp/report/cloud-run.json", "w"), indent=1)
PY
cd /tmp/report && git -C /tmp/run log -1 --format='%an%n%ae' "$SHA" > /tmp/who
url=$(git -C /tmp/run remote get-url origin)
blob=$(git -C /tmp/run hash-object -w /tmp/report/cloud-run.json)
tree=$(printf '100644 blob %s\tcloud-run.json\n' "$blob" | git -C /tmp/run mktree)
export GIT_AUTHOR_NAME="$(sed -n 1p /tmp/who)" GIT_AUTHOR_EMAIL="$(sed -n 2p /tmp/who)"
export GIT_COMMITTER_NAME="$GIT_AUTHOR_NAME" GIT_COMMITTER_EMAIL="$GIT_AUTHOR_EMAIL"
commit=$(git -C /tmp/run commit-tree "$tree" -m "cloud run $TOPIC of ${SHA:0:12}: exit $CODE")
git -C /tmp/run push -q origin "$commit:refs/heads/claude/run-$TOPIC" && echo "REPORT PUSHED, exit $CODE after $SECS s"
"""

TASK = """cloud-run {topic}: run one prepared script and wait for it. Change nothing, fix nothing, open no pull request.

1. Save the script below exactly as it is to /tmp/cloud-run.sh.
2. Start it: `nohup bash /tmp/cloud-run.sh > /tmp/cloud-run.out 2>&1 & echo $! > /tmp/cloud-run.pid`
3. It can take up to {minutes} minutes and this machine sleeps when you stop, so keep waiting: call
   `timeout 570 tail --pid=$(cat /tmp/cloud-run.pid) -f /dev/null; tail -c 300 /tmp/cloud-run.out` (tool timeout 600000 ms) again and
   again until the script has ended.
4. When /tmp/cloud-run.out says REPORT PUSHED you are done: answer with that line. If it ended without that line, answer with the last
   lines of /tmp/cloud-run.out and /tmp/run.log. A failing command is a normal result, not something to repair.

```bash
{script}```
"""


class Refused(Exception):
    pass


def git(*a: str) -> str:
    r = subprocess.run(["git", *a], capture_output=True, text=True, timeout=60)
    if r.returncode:
        raise Refused(f"git {a[0]}: {r.stderr.strip()[:200]}")
    return r.stdout.strip()


def load() -> list[dict[str, Any]]:
    try:
        rows = json.loads(STATE.read_text())
    except (OSError, ValueError):
        return []
    return [r for r in rows if isinstance(r, dict) and time.time() - r.get("at", 0) < KEEP_S]


def save(rows: list[dict[str, Any]]) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(rows, indent=1))
    tmp.replace(STATE)


def branch(topic: str) -> str:
    return f"refs/heads/claude/run-{topic}"


def reported() -> set[str]:
    """Topics whose report is on the remote."""
    out = git("ls-remote", "origin", "refs/heads/claude/run-*")
    return {x.split("refs/heads/claude/run-", 1)[1] for x in out.splitlines() if "/run-" in x}


def state_of(row: dict[str, Any], done: set[str], now: float) -> str:
    if row["topic"] in done:
        return "reported"
    return "silent" if now - row["at"] > SILENT_AFTER_S else "running"


def check_caps(rows: list[dict[str, Any]], done: set[str], now: float) -> None:
    running = [r["topic"] for r in rows if state_of(r, done, now) == "running"]
    if len(running) >= MAX_RUNNING:
        raise Refused(f"{MAX_RUNNING} cloud runs are going ({', '.join(running)}): wait for one")
    if sum(now - r["at"] < 3600 for r in rows) >= MAX_STARTS_PER_HOUR:
        raise Refused(f"{MAX_STARTS_PER_HOUR} cloud runs were started in the last hour")


def task(sha: str, topic: str, cmd: str, minutes: int) -> str:
    script = SCRIPT
    for k, v in (("SHA", sha), ("TOPIC", topic), ("LIMIT", str(minutes * 60)), ("CMD", cmd)):
        script = script.replace(f"__{k}__", shlex.quote(v), 1)
    return TASK.format(topic=topic, minutes=minutes, script=script)


def launch(text: str, model: str) -> str:
    """`claude --cloud` wants a terminal: give it one of its own, read the session id, and leave it."""
    ours, theirs = pty.openpty()
    p = subprocess.Popen(
        ["claude", "--cloud", text, "--model", model],
        stdin=theirs, stdout=theirs, stderr=theirs, start_new_session=True,
    )  # fmt: skip
    os.close(theirs)
    said, end = b"", time.monotonic() + STARTED_IN_S
    try:
        while time.monotonic() < end:
            if select.select([ours], [], [], 0.5)[0]:
                try:
                    chunk = os.read(ours, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                said += chunk
                if b"Trust this" in said:
                    raise Refused(
                        "Claude Code does not know this folder yet: run this from a folder you already use it in"
                    )
            elif p.poll() is not None:
                break
    finally:
        if p.poll() is None:
            p.terminate()
        p.wait(10)
        os.close(ours)
    plain = re.sub(rb"\x1b\[[0-9;?<>]*[a-zA-Z]", b"", said).decode(errors="replace")
    m = SESSION.search(plain)
    if not m:
        raise Refused("no cloud session was made: " + " ".join(plain.split())[-300:])
    return m[0]


def start(a: argparse.Namespace) -> int:
    if not TOPIC.fullmatch(a.topic):
        raise Refused("topic: 2-40 of a-z, 0-9 and '-'")
    sha = git("rev-parse", "--verify", f"{a.commit}^{{commit}}")
    if not SHA.fullmatch(sha) or not git("branch", "-r", "--contains", sha):
        raise Refused(f"{a.commit} is not on GitHub yet: push its branch first")
    rows, done, now = load(), reported(), time.time()
    if a.topic in done or any(r["topic"] == a.topic for r in rows):
        raise Refused(f"topic {a.topic} is taken: every run gets a name of its own")
    check_caps(rows, done, now)
    session = launch(task(sha, a.topic, a.cmd, a.minutes), a.model)
    rows.append({"topic": a.topic, "sha": sha, "cmd": a.cmd, "session": session, "at": now})
    save(rows)
    print(f"started {a.topic}: {sha[:12]} in https://claude.ai/code/{session}")
    return 0


def result(a: argparse.Namespace) -> int:
    if not TOPIC.fullmatch(a.topic):
        raise Refused("topic: 2-40 of a-z, 0-9 and '-'")
    if a.topic not in reported():
        print("no report yet")
        return 3
    git("fetch", "-q", "origin", branch(a.topic))
    raw = git("show", "FETCH_HEAD:cloud-run.json")
    r = json.loads(raw)
    mine = next((x for x in load() if x["topic"] == a.topic), None)
    if mine and mine["sha"] != r.get("sha"):
        raise Refused(f"the report is about {r.get('sha')}, asked was {mine['sha']}")
    print(raw if a.json else short(r))
    return 0 if r.get("exit") == 0 else 1


def short(r: dict[str, Any]) -> str:
    out = [
        f"{r.get('topic')}: exit {r.get('exit')} after {int(r.get('seconds') or 0) // 60} min on {str(r.get('sha'))[:12]} ({r.get('command')})",
        *(f"  {x}" for x in r.get("counts") or []),
        *(f"  {x}" for x in r.get("failed") or []),
    ]
    if r.get("exit") and not r.get("failed"):
        out += ["  last lines:", *(f"  {x}" for x in (r.get("tail") or [])[-12:])]
    return "\n".join(out)


def ring(a: argparse.Namespace) -> int:
    row = next((r for r in load() if r["topic"] == a.topic), None)
    if row is None:
        raise Refused(f"no run {a.topic} was started from here")
    r = subprocess.run(
        ["claude", "-p", a.text, "--cloud", row["session"], "--output-format", "json"],
        capture_output=True, text=True, timeout=60,
    )  # fmt: skip
    print((r.stdout or r.stderr).strip()[:400])
    return r.returncode


def show(_: argparse.Namespace) -> int:
    rows, now = load(), time.time()
    done = reported() if rows else set()
    for r in rows:
        if now - r["at"] < 86400:
            print(f"{state_of(r, done, now):9} {r['topic']:24} {r['sha'][:12]} {int((now - r['at']) / 60):4} min ago  https://claude.ai/code/{r['session']}")  # fmt: skip
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = p.add_subparsers(required=True)
    s = sub.add_parser("start")
    s.add_argument("commit")
    s.add_argument("topic")
    s.add_argument("--cmd", default="make check")
    s.add_argument("--model", default="sonnet")
    s.add_argument("--minutes", type=int, default=60, choices=range(1, 91), metavar="1-90")
    s.set_defaults(do=start)
    s = sub.add_parser("result")
    s.add_argument("topic")
    s.add_argument("--json", action="store_true")
    s.set_defaults(do=result)
    s = sub.add_parser("ring")
    s.add_argument("topic")
    s.add_argument("text")
    s.set_defaults(do=ring)
    sub.add_parser("list").set_defaults(do=show)
    a = p.parse_args(argv)
    try:
        return a.do(a)
    except (Refused, subprocess.TimeoutExpired) as e:
        print(f"cloud-run: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
