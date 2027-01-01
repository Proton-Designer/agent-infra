#!/usr/bin/env python3
"""Stand-in for `claude auth status` / `claude auth login` (tests only), behaving as the real one did in a trial on an empty
folder on 31 Dec 2026: it calls `open`, prints the link as a terminal hyperlink and waits at "Paste code here if prompted >";
a code without "#" is asked for again; a wrong one ends the command with "That code wasn't accepted".

The folder (CLAUDE_CONFIG_DIR, else ~/.claude) holds `fake-login.json` (the stored login) and `fake-mode` (how to misbehave).
Codes: right#… signs the same person in until 30 days on, other#… another person, same#… succeeds and changes nothing."""

import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

folder = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
stored = folder / "fake-login.json"


def login() -> dict:
    try:
        return json.loads(stored.read_text())
    except (OSError, ValueError):
        return {"loggedIn": False}


def save(email: str) -> None:
    ends = (datetime.now(UTC) + timedelta(days=30)).isoformat()
    folder.mkdir(parents=True, exist_ok=True)
    stored.write_text(json.dumps({"loggedIn": True, "authMethod": "claude.ai", "email": email, "orgId": "org-1", "loginExpiresAt": ends}))  # fmt: skip


def say(text: str) -> None:
    sys.stdout.write(text)
    sys.stdout.flush()


if sys.argv[1:3] == ["auth", "status"]:
    print(json.dumps(login()))
    sys.exit(0 if login()["loggedIn"] else 1)
assert sys.argv[1:] == ["auth", "login", "--claudeai"], sys.argv
try:
    mode = (folder / "fake-mode").read_text().strip()
except OSError:
    mode = ""
(folder / "fake-pid").write_text(str(os.getpid()))
if mode == "hang":
    time.sleep(3600)
url = "http://evil.example/x" if mode == "badlink" else "https://claude.ai/oauth/authorize?state=s3cretstate"  # fmt: skip
subprocess.run(["open", url], check=False)
say(f"Opening browser to sign in…\nIf the browser didn't open, visit:\n\x1b]8;;{url}\x07{url}\x1b]8;;\x07\n")  # fmt: skip
say("Paste code here if prompted > ")
if mode == "ends":
    time.sleep(1)
    sys.exit(1)
while True:
    code = sys.stdin.readline().strip()
    if "#" in code:
        break
    say("\nThat doesn’t look like the full code. Copy all of it, including the # in the middle.\n")
    say("Paste code here if prompted > ")
say("\nFinishing sign-in…\n")
kind = code.split("#")[0]
if kind == "right":
    save("owner@example.com")
elif kind == "other":
    save("someone@example.com")
elif kind != "same":
    say(
        "Couldn't log in: That code wasn't accepted. It may be incomplete, expired, already used.\n"
    )
    sys.exit(1)
say("Login successful.\n")
