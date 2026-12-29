#!/usr/bin/env python3
"""Stand-in for the claude TUI in a real tmux pane (tests only). Parses --session-id/--resume like the real one.
Env (baked into the wrapper script): FAKE_PROJECTS (transcript root), FAKE_OWNER (test process; ends when it does), AGENT_TEAM_DIR / AGENT_TEAM_AGENT (exported by launch.sh).
 - prints the ready banner (prompt glyph + bypass footer, what dialogs.at_prompt looks for), and like the real one shows
   what is typed but not yet sent INSIDE that box
 - BUSY-<agent> file in AGENT_TEAM_DIR -> a spinner line redrawn in place (looks mid-turn)
 - "Checkpoint:*"/"Usage pause:*" -> (checkpoint) rewrites RESUME_PLAN-<agent>.md ; every typed line is logged to messages-<agent>.log
 - "/compact*" -> shrinks the transcript context ; "/clear" -> same ; both log to ops-<agent>.log
"""

import codecs
import json
import os
import select
import sys
import time
import tty

args = sys.argv[1:]
sid = ""
for i, a in enumerate(args):
    if a in ("--session-id", "--resume") and i + 1 < len(args):
        sid = args[i + 1]
team = os.environ["AGENT_TEAM_DIR"]
agent = os.environ["AGENT_TEAM_AGENT"]
proj = os.environ.get("FAKE_PROJECTS", "")
owner = int(os.environ.get("FAKE_OWNER") or 0)


def orphaned():
    """Has the test process that started this gone? A run that is killed runs no teardown, and the pane lives in the tmux server,
    outside the run's process group: without this it stays for hours and keeps its temp folders open."""
    if not owner:
        return False
    try:
        os.kill(owner, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        pass
    return False


def log(name, text):
    with open(os.path.join(team, f"{name}-{agent}.log"), "a") as f:
        f.write(text + "\n")


def write_ctx(tokens):
    if not proj or not sid:
        return
    d = os.path.join(proj, "p")
    os.makedirs(d, exist_ok=True)
    row = {
        "type": "assistant",
        "message": {
            "model": "claude-sonnet-5-5",
            "usage": {
                "input_tokens": 1,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": tokens,
            },
        },
    }
    open(os.path.join(d, sid + ".jsonl"), "w").write(json.dumps(row) + "\n")


def box(text=""):
    print(f"\n❯ {text}\n  ⏵⏵ bypass permissions on", flush=True)


fd = sys.stdin.fileno()
if os.isatty(fd):
    tty.setcbreak(fd)  # no echo, no line buffering: the box is ours to draw
utf8 = codecs.getincrementaldecoder("utf-8")("ignore")
typed = ""
log("starts", "resume" if "--resume" in args else "new")
print("fake claude ready", end="")
box()
busy = os.path.join(team, f"BUSY-{agent}")
t = 0
was = False
while True:
    r, _, _ = select.select([fd], [], [], 0.4)
    if orphaned():
        break
    if os.path.exists(busy):
        t += 1
        was = True
        print(f"\r\033[K✢ Working… ({t}s · esc to interrupt)", end="", flush=True)
    elif was:
        was = False
        print("\r\033[K", end="")
        box(typed)
    if not r:
        continue
    got = os.read(fd, 4096)
    if not got:
        break
    *lines, typed = (typed + utf8.decode(got)).replace("\r", "\n").split("\n")
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        log("messages", line)
        if line.startswith(("Checkpoint:", "Usage pause:")):
            open(os.path.join(team, f"RESUME_PLAN-{agent}.md"), "w").write(
                f"# RESUME_PLAN\nsaved at {time.time()}\n"
            )
            print("checkpointed", flush=True)
        elif line.startswith("/compact"):
            log("ops", "compact")
            write_ctx(20_000)
            print("Compacted", flush=True)
        elif line == "/clear":
            log("ops", "clear")
            write_ctx(5_000)
            print("cleared", flush=True)
        if line == "quit":
            sys.exit(0)
    box(typed)
