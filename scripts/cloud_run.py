#!/usr/bin/env python3
"""CLOUD-RUN (item 14): run a command on one pushed commit in a Claude cloud session, started from this machine; its report comes back
on a git branch. It takes test load off the Mini: a cloud session has a machine of its own.

  scripts/cloud_run.py start <commit> <topic> [--cmd "make check"] [--model sonnet]
  scripts/cloud_run.py start <commit> <topic> --split 3     the full check dealt out over 3 machines (no browser tests there)
  scripts/cloud_run.py list                      runs of the last day: running, reported or silent
  scripts/cloud_run.py result <topic>            the report (exit 0 = the command passed, 1 = it failed, 3 = no report yet)
  scripts/cloud_run.py ring <topic> "<text>"     one more message into that session

The session gets a fixed script (SCRIPT) and only starts it and waits: the script checks out the commit, runs the command, builds the
report from the log and pushes it to `claude/run-<topic>`, a branch with that one file. Nothing is checked out here to read it.
A report says what a cloud machine saw. It is information, never proof for a gate or a release: `make check` on the Mini is that.
It uses the plan of the Claude account this shell is signed in to; the machine itself costs nothing (docs/runbooks/cloud-run.md)."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import pty
import re
import select
import shlex
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

MAX_RUNNING, MAX_STARTS_PER_HOUR = 6, 20  # machines, for everybody on this Mac together
MAX_SPLIT = 4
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
export SCRIPT=$(python3 -c 'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1]).read().strip().encode()).hexdigest())' "$0")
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
    "script": os.environ["SCRIPT"],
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


@contextmanager
def alone() -> Iterator[None]:
    """One start at a time: two that overlap would each count without the other, and one would be forgotten."""
    STATE.parent.mkdir(parents=True, exist_ok=True)
    with open(STATE.with_suffix(".lock"), "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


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


def check_caps(rows: list[dict[str, Any]], done: set[str], now: float, wanted: int = 1) -> None:
    running = [r["topic"] for r in rows if state_of(r, done, now) == "running"]
    if len(running) + wanted > MAX_RUNNING:
        raise Refused(
            f"at most {MAX_RUNNING} cloud runs at once; going now: {', '.join(running) or 'none'}"
        )
    if sum(now - r["at"] < 3600 for r in rows) + wanted > MAX_STARTS_PER_HOUR:
        raise Refused(f"at most {MAX_STARTS_PER_HOUR} cloud runs are started in an hour")


# the Makefile's own definition of a browser test: a cloud machine has no browser, so they would only be skipped
BROWSER = r"tests\.console\.browser_page|import browser_page|[^a-zA-Z_]q\.find_browser."


def parts(sha: str, n: int) -> list[str]:
    """The full check of that commit as n commands that can run side by side: every test file is in exactly one, dealt out by size.
    The first also does lint, format and types, the last the serial tests that need no browser."""
    listed = [x.split(None, 4) for x in git("ls-tree", "-r", "-l", sha, "tests").splitlines()]
    size = {
        p: int(b)
        for *_, b, p in listed
        if re.fullmatch(r"(test_.*|.*_test)\.py", p.rsplit("/", 1)[-1])
    }
    if not size:
        raise Refused("that commit has no tests")
    r = subprocess.run(
        ["git", "grep", "-lE", BROWSER, sha, "--", "tests"], capture_output=True, text=True
    )
    named = {x.split(":", 1)[1] for x in r.stdout.splitlines()} & set(size)
    browser = sorted(f for f in named if "test_browser_tests_are_serial" not in f)  # it reads them
    hands: list[list[str]] = [[] for _ in range(n)]
    held = [0] * n
    for f in sorted(size, key=lambda f: (-size[f], f)):
        i = held.index(min(held))
        hands[i].append(f)
        held[i] += size[f]
    cmds = [f"uv run pytest -q -n 4 -m 'not serial' {shlex.join(sorted(h))}" for h in hands]
    cmds[0] = f"uv run ruff check . && uv run ruff format --check . && uv run pyright && {cmds[0]}"
    left_out = " ".join(f"--ignore={shlex.quote(f)}" for f in browser)
    # both always run: a failure in the first must not hide the second
    cmds[-1] = f"{cmds[-1]}; a=$?; uv run pytest -q -m serial {left_out}; b=$?; exit $((a | b))"
    return cmds


def script_for(sha: str, topic: str, cmd: str, minutes: int) -> str:
    script = SCRIPT
    for k, v in (("SHA", sha), ("TOPIC", topic), ("LIMIT", str(minutes * 60)), ("CMD", cmd)):
        script = script.replace(f"__{k}__", shlex.quote(v), 1)
    return script


def fingerprint(script: str) -> str:
    return hashlib.sha256(script.strip().encode()).hexdigest()


def task(sha: str, topic: str, cmd: str, minutes: int) -> str:
    return TASK.format(topic=topic, minutes=minutes, script=script_for(sha, topic, cmd, minutes))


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
    cmds = parts(sha, a.split) if a.split else [a.cmd]
    names = [f"{a.topic}-p{i + 1}" for i in range(a.split)] if a.split else [a.topic]
    if not all(TOPIC.fullmatch(x) for x in names):
        raise Refused("topic: a little shorter, for a split run")
    with alone():
        rows, done, now = load(), reported(), time.time()
        taken = done | {r["topic"] for r in rows} | {r.get("group") for r in rows}
        if {a.topic, *names} & taken:
            raise Refused(f"topic {a.topic} is taken: every run gets a name of its own")
        check_caps(rows, done, now, len(cmds))
        for name, cmd in zip(names, cmds, strict=True):
            session = launch(task(sha, name, cmd, a.minutes), a.model)
            row = {"topic": name, "sha": sha, "cmd": cmd, "session": session, "at": now}
            row["script"] = fingerprint(script_for(sha, name, cmd, a.minutes))
            rows.append(row | ({"group": a.topic, "of": len(cmds)} if a.split else {}))
            save(rows)  # after each: a later one that is refused does not lose the ones that run
            print(f"started {name}: {sha[:12]} in https://claude.ai/code/{session}")
    return 0


def result(a: argparse.Namespace) -> int:
    if not TOPIC.fullmatch(a.topic):
        raise Refused("topic: 2-40 of a-z, 0-9 and '-'")
    rows, done = load(), reported()
    group = [r for r in rows if r.get("group") == a.topic]
    codes = [one(r["topic"], rows, done, a.json) for r in group] or [
        one(a.topic, rows, done, a.json)
    ]
    if group and len(group) < group[0]["of"]:
        print(f"{group[0]['of'] - len(group)} of {group[0]['of']} parts were never started")
        codes.append(1)
    return 1 if 1 in codes else max(codes)


def one(topic: str, rows: list[dict[str, Any]], done: set[str], raw_json: bool) -> int:
    if topic not in done:
        print(f"{topic}: no report yet")
        return 3
    git("fetch", "-q", "origin", branch(topic))
    raw = git("show", "FETCH_HEAD:cloud-run.json")
    try:
        r = json.loads(raw)
    except ValueError:
        raise Refused(f"the report of {topic} cannot be read") from None
    mine = next((x for x in rows if x["topic"] == topic), None)
    if mine and mine["sha"] != r.get("sha"):
        raise Refused(f"the report is about {r.get('sha')}, asked was {mine['sha']}")
    # the session writes the script down again before it runs it: a test file lost on the way would look like a pass
    if mine and (
        mine["cmd"] != r.get("command") or mine.get("script", r.get("script")) != r.get("script")
    ):
        raise Refused(
            f"{topic} did not run what was asked (its script was changed): start it again"
        )
    print(raw if raw_json else short(r))
    return 0 if r.get("exit") == 0 else 1


def short(r: dict[str, Any]) -> str:
    out = [
        f"{r.get('topic')}: exit {r.get('exit')} after {int(r.get('seconds') or 0) // 60} min on {str(r.get('sha'))[:12]} ({str(r.get('command'))[:90]})",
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
    what = s.add_mutually_exclusive_group()
    what.add_argument("--cmd", default="make check")
    what.add_argument("--split", type=int, choices=range(2, MAX_SPLIT + 1), default=0)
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
