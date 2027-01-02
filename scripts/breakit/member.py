"""A stand-in for `claude` that works: for a row that needs members who read their messages and answer. It keeps the login it
STARTED with, as the real one does, runs the hooks of its own --settings file, and in a turn that works reads its hub inbox and
answers each message the owner wrote. Only the drill runs it, in the copy's folder (HOME).

Its login is `fake-login.json` in its config folder, with an `id`. Once that id stands in `fake-ended` there, every turn of a
session that started with it fails as Claude Code's does ("Login expired"), also after somebody has signed in again. `claude auth`
is tests/hub_teams/fake_claude_login.py. What it did is written to HOME/member-logs/<agent>.jsonl."""

from __future__ import annotations

import codecs
import json
import os
import select
import subprocess
import sys
import time
import tty
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

LOGIN_TOOL = Path(__file__).resolve().parents[2] / "tests" / "hub_teams" / "fake_claude_login.py"
LOGS, LOGIN, ENDED = "member-logs", "fake-login.json", "fake-ended"
EXPIRED = "Login expired \u00b7 Please run /login"


def option(args: list[str], *names: str) -> str:
    """The value behind one of these options, the last one given; "" without."""
    got = [args[i + 1] for i, a in enumerate(args[:-1]) if a in names]
    return got[-1] if got else ""


class Member:
    def __init__(self, args: list[str]) -> None:
        self.session = option(args, "--session-id", "--resume")
        self.came = "resume" if "--resume" in args else "startup"
        self.hooks = json.loads(Path(option(args, "--settings")).read_text()).get("hooks", {})
        self.config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
        talk = self.config / "projects" / "-drill"
        talk.mkdir(parents=True, exist_ok=True)
        self.talk = talk / f"{self.session}.jsonl"
        logs = Path.home() / LOGS
        logs.mkdir(exist_ok=True)
        self.log_file = logs / f"{os.environ['AGENT_TEAM_AGENT']}.jsonl"
        self.login = self._login()
        self.rings: list[subprocess.Popen[str]] = []

    def _login(self) -> str:
        try:
            return str(json.loads((self.config / LOGIN).read_text()).get("id", "new"))
        except (OSError, ValueError):
            return ""

    def signed_out(self) -> bool:
        try:
            return self.login in (self.config / ENDED).read_text().split()
        except OSError:
            return not self.login

    def log(self, what: str, **more: Any) -> None:
        line = {"at": time.time(), "what": what, "session": self.session, **more}
        with self.log_file.open("a") as f:
            f.write(json.dumps(line) + "\n")

    def _reply(self, text: str, error: str = "") -> None:
        """One line of the conversation's file, in the shape the supervisor and the hooks read."""
        usage = {"input_tokens": 1, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 9}
        message = {"role": "assistant", "content": [{"type": "text", "text": text}], "usage": usage}
        row: dict[str, Any] = {"type": "assistant", "sessionId": self.session, "message": message}
        row["timestamp"] = datetime.now(UTC).isoformat()
        if error:
            row |= {"error": error, "isApiErrorMessage": True}
        with self.talk.open("a") as f:
            f.write(json.dumps(row) + "\n")

    def hook(self, event: str, **data: Any) -> list[str]:
        """Runs the event's hooks; the reasons of a Stop hook that wants one more turn."""
        again = []
        about = {"session_id": self.session, "cwd": os.getcwd(), "hook_event_name": event, "transcript_path": str(self.talk)}  # fmt: skip
        for group in self.hooks.get(event, []):
            if group.get("matcher") and group["matcher"] != data.get("error"):
                continue
            for h in group["hooks"]:
                body, argv = json.dumps({**about, **data}), ["/bin/sh", "-c", h["command"]]
                if h.get(
                    "asyncRewake"
                ):  # it waits beside the session and wakes it by ending with 2
                    p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)  # fmt: skip
                    assert p.stdin
                    p.stdin.write(body)
                    p.stdin.close()
                    self.rings.append(p)
                    continue
                done = subprocess.run(argv, input=body, capture_output=True, text=True, timeout=h.get("timeout", 10) + 5, check=False)  # fmt: skip
                if event == "Stop" and '"block"' in done.stdout:
                    again.append(str(json.loads(done.stdout)["reason"]))
        return again

    def _hub(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        head = {"Authorization": f"Bearer {os.environ['HUB_TOKEN']}", "Content-Type": "application/json"}  # fmt: skip
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(os.environ["HUB_URL"] + path, method=method, data=data, headers=head)  # fmt: skip  # noqa: S310
        with urllib.request.urlopen(req, timeout=10) as got:  # noqa: S310
            return json.load(got)

    def _answer(self) -> None:
        got = self._hub("GET", "/v1/inbox?wait=0&limit=50")["messages"]
        for m in got:
            if m["from"]["id"] == "ayman":
                self._hub("POST", "/v1/dm/ayman/messages", {"body": f"Answer to {m['seq']}"})
                self.log("answered", seq=m["seq"])
        if got:
            self._hub("POST", "/v1/inbox/read", {"up_to_seq": max(m["seq"] for m in got)})

    def turn(self, line: str, deep: int = 0) -> None:
        self.hook("UserPromptSubmit", prompt=line)
        if self.signed_out():
            self.log("failed")
            self._reply(EXPIRED, "authentication_failed")
            print(f"\n  \u23bf  {EXPIRED}", flush=True)
            self.hook("StopFailure", error="authentication_failed")
            return
        try:
            self._answer()
        except OSError as e:
            self.log("hub away", error=type(e).__name__)
        self.log("worked")
        self._reply("Done.")
        print("\n\u23fa Done.", flush=True)
        for reason in self.hook("Stop", stop_hook_active=bool(deep)):
            if deep < 3:
                self.turn(reason, deep + 1)

    def run(self) -> None:
        fd = sys.stdin.fileno()
        tty.setcbreak(fd)
        decode, typed = codecs.getincrementaldecoder("utf-8")("ignore"), ""
        self.log("start", came=self.came)
        self.hook("SessionStart", source=self.came)
        self._prompt("")
        while True:
            ready, _, _ = select.select([fd], [], [], 0.4)
            for p in [p for p in self.rings if p.poll() is not None]:
                self.rings.remove(p)
                assert p.stderr
                said = p.stderr.read().strip()
                if p.returncode == 2:
                    self.turn(said[:200])
                    self._prompt(typed)
            if not ready:
                continue
            got = os.read(fd, 4096)
            if not got:
                return
            *lines, typed = (typed + decode.decode(got)).replace("\r", "\n").split("\n")
            for line in lines:
                if line.strip():
                    self.turn(line.strip())
            self._prompt(typed)

    @staticmethod
    def _prompt(typed: str) -> None:
        print(f"\n\u276f {typed}\n  \u23f5\u23f5 auto mode on", flush=True)


def main(args: list[str]) -> None:
    if args[:1] == ["auth"]:
        os.execv(sys.executable, [sys.executable, str(LOGIN_TOOL), *args])
    Member(args).run()


if __name__ == "__main__":
    main(sys.argv[1:])
