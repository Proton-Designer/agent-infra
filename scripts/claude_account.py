#!/usr/bin/env python3
"""TWO-ACCOUNTS: move one always-on service to another Claude config folder, or back.

  scripts/claude_account.py status
  scripts/claude_account.py check SERVICE FOLDER            the preflight alone: changes nothing
  scripts/claude_account.py use SERVICE FOLDER [--idle]     preflight, write the line, restart the service
  scripts/claude_account.py back SERVICE [--idle]           the default again, restart the service
  scripts/claude_account.py prepare SERVICE FOLDER [--list] copy the MCP servers of the service's folder that FOLDER
                                                            lacks (--list: name them, write nothing)
  scripts/claude_account.py approve-agents                  Ayman's one yes for his always-on agents' homes (his own terminal)
  scripts/claude_account.py revoke-agents                   take that yes back

Services: librarian, jarvis-orch (needs --idle: only while Ayman is not talking to it), jarvis-haiku, jarvis-nightly. The sorter
chooses its account in Settings, Sources and sorting. Prints no address, id or token; signs in nowhere.

The approval (hub_teams/accounts.py) lets the launch trust the home the code names for each service, on whichever account it
runs, and lets jarvis-orch be moved although its bypass question is unanswered there. Jarvis's own supervisor trusts its folder
and answers bypass with or without the approval, so revoke-agents does not stop that. No agent, hook or hub message may give it. What it cannot enforce:
any program running as Ayman could write the same file; refusing a non-terminal or a Claude Code shell only stops mistakes."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "claude_accounts", REPO / "hub_teams" / "accounts.py"
)
assert _spec and _spec.loader
accounts = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(accounts)

HOME = Path.home()
MAIN = HOME / ".claude"
CLAUDE = os.environ.get("CLAUDE_BIN") or "claude"
APPROVE = "scripts/claude_account.py approve-agents"
# said before his yes and after taking it back: the approval does not gate the orchestrator's launch
JARVIS = (
    "its supervisor trusts its folder and answers the bypass question at launch with or without this approval;\n"
    "  the approval only gates moving it to another account (claude_account.py use)"
)
# the folder the service's session starts in (folder trust and project MCP servers are kept per account, by this path)
CWD = {
    "librarian": Path(os.environ.get("LIBRARIAN_DIR") or HOME / accounts.HOMES["librarian"]),
    "jarvis-orch": Path(os.environ.get("ORCH_HOME") or HOME / accounts.HOMES["jarvis-orch"]),
}
RESTART = {
    "librarian": [[str(REPO / "scripts" / "librarian.sh"), "stop"]],  # the watchdog starts it again within a minute
    "jarvis-orch": [["tmux", "kill-session", "-t", "=jarvis-orch"], ["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/com.jarvis.orchestrator"]],
}  # fmt: skip


def load(file: Path) -> dict:
    try:
        return json.loads(file.read_text())
    except (OSError, ValueError):
        return {}


def signed_in(folder: Path) -> dict:
    """`claude auth status` for that folder (it spends nothing)."""
    env = {k: v for k, v in os.environ.items() if k != "CLAUDE_CONFIG_DIR"}
    if folder != MAIN:
        env["CLAUDE_CONFIG_DIR"] = str(folder)
    try:
        out = subprocess.run(
            [CLAUDE, "auth", "status"], env=env, capture_output=True, text=True, timeout=60
        ).stdout
        return json.loads(out)
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}


def state_file(folder: Path) -> Path:
    return HOME / ".claude.json" if folder == MAIN else folder / ".claude.json"


def check(service: str, folder: Path) -> tuple[list[str], list[str]]:
    """(what stands in the way, what to know)."""
    stop: list[str] = []
    note: list[str] = []
    if not folder.is_dir():
        return [f"{folder} does not exist (scripts/setup-account.sh --dir {folder} makes it)"], note
    status = signed_in(folder)
    if not status.get("loggedIn"):
        return [f"{folder} is not signed in: CLAUDE_CONFIG_DIR={folder} claude, then /login"], note
    if status.get("email") and status.get("email") == signed_in(MAIN).get("email"):
        note.append("it is signed in to the SAME account as ~/.claude")
    cwd = CWD.get(service)
    if cwd is None:
        return stop, note
    settings = load(folder / "settings.json")
    if not (settings.get("enabledPlugins") or {}).get("agent-hub@agent-infra"):
        stop.append(
            f"the agent-hub plugin is not on there: scripts/setup-account.sh --dir {folder}"
        )
    mine = (load(state_file(MAIN)).get("projects") or {}).get(str(cwd)) or {}
    theirs = (load(state_file(folder)).get("projects") or {}).get(str(cwd)) or {}
    covered = accounts.covers(service, cwd)
    again = f"cd {cwd} && CLAUDE_CONFIG_DIR={folder} claude"
    once = f"run {APPROVE} once, in your own terminal (it covers every service, on every account)"
    if accounts.approved() and not covered:  # e.g. a folder set by the environment
        once = f"your approval covers only the folders the code names, not this one: {again}, accept, leave"
    if not theirs.get("hasTrustDialogAccepted"):
        if covered:
            note.append("the folder is not trusted there yet: the launch sets that (your approval)")
        else:
            stop.append(f"the folder is not trusted there: {once}")
    for name in sorted(set(mine.get("mcpServers") or {}) - set(theirs.get("mcpServers") or {})):
        stop.append(
            f"MCP server '{name}' of that folder is only in the first account: add it there (claude mcp add, in {cwd}, with CLAUDE_CONFIG_DIR={folder})"
        )
    if service == "jarvis-orch":
        if not settings.get("skipDangerousModePermissionPrompt"):
            if covered and service in accounts.BYPASS:
                note.append(
                    "the bypass-permissions question was never answered there: the launch answers it (your approval)"
                )
            else:
                stop.append(f"the bypass-permissions question was never answered there: {once}")
        note.append(
            "--chrome works only if the Chrome extension is signed in to the same account as the session"
        )
    return stop, note


class Refused(Exception):
    """Why nothing was written. Never carries anything read from a file."""


def read_state(file: Path) -> tuple[bytes | None, dict]:
    """(the bytes, the content). Unlike load(), a file that cannot be read stops us: writing over it would lose it."""
    try:
        raw = file.read_bytes()
    except FileNotFoundError:
        return None, {}
    except OSError:
        raise Refused(f"{file} cannot be read") from None
    try:
        data = json.loads(raw)
    except ValueError:
        raise Refused(f"{file} is not valid JSON") from None
    if not isinstance(data, dict):
        raise Refused(f"{file} is not what Claude Code writes")
    return raw, data


def private_temp(beside: Path, data: bytes) -> Path:
    """A new file next to `beside`, mode 600 from the start."""
    fd, name = tempfile.mkstemp(prefix=".claude.json.", suffix=".tmp", dir=beside.parent)
    with os.fdopen(fd, "wb") as out:
        out.write(data)
        out.flush()
        os.fsync(out.fileno())
    return Path(name)


def swap(file: Path, before: bytes | None, data: dict) -> Path | None:
    """Replace `file` in one step if it still holds `before` (Claude Code writes it too). Returns the backup."""
    new = private_temp(file, (json.dumps(data, indent=2) + "\n").encode())
    backup = None
    try:
        if before is not None:
            backup = file.with_name(f"{file.name}.before-prepare-{time.strftime('%Y%m%d-%H%M%S')}")
            private_temp(file, before).replace(backup)
        if read_state(file)[0] != before:
            if backup:
                backup.unlink()
            raise Refused(
                f"{file} changed while this ran (a claude session in that folder?): run it again"
            )
        new.replace(file)
    finally:
        new.unlink(missing_ok=True)
    return backup


def project(data: dict, cwd: Path, file: Path) -> dict:
    """The entry for `cwd`, made if missing."""
    projects = data.setdefault("projects", {})
    entry = projects.setdefault(str(cwd), {}) if isinstance(projects, dict) else None
    if not isinstance(entry, dict) or not isinstance(entry.setdefault("mcpServers", {}), dict):
        raise Refused(f"{file} is not what Claude Code writes")
    return entry


def connectors(folder: Path) -> set[str]:
    names = load(state_file(folder)).get("claudeAiMcpEverConnected")
    return {x for x in names if isinstance(x, str)} if isinstance(names, list) else set()


def prepare(service: str, folder: Path, listing: bool) -> int:
    """Names only on the screen: a server entry can hold an auth header."""
    cwd = CWD.get(service)
    if cwd is None:
        print(f"{service}: has no folder of its own, so there is nothing to copy")
        return 0
    if not folder.is_dir():
        print(
            f"NOT READY: {folder} does not exist (scripts/setup-account.sh --dir {folder} makes it)"
        )
        return 1
    if folder.resolve() == MAIN.resolve():
        print("that is the first account: there is nothing to copy")
        return 2
    target = state_file(folder).resolve()
    try:
        source = state_file(MAIN)
        mine = project(read_state(source)[1], cwd, source)["mcpServers"]
        before, data = read_state(target)
        theirs = project(data, cwd, target)["mcpServers"]
        add = sorted(set(mine) - set(theirs))
        kept = sorted(set(mine) & set(theirs))
        if kept:
            print("already there, left as they are:", ", ".join(kept))
        if not add:
            print("nothing to copy")
        elif listing:
            print("would copy:", ", ".join(add))
        else:
            theirs.update({name: mine[name] for name in add})
            backup = swap(target, before, data)
            print("copied:", ", ".join(add))
            if backup:
                print("the file as it was:", backup)
    except Refused as why:
        print("NOT DONE:", why)
        return 1
    if service == "jarvis-orch":
        first, second = connectors(MAIN), connectors(folder)
        print(
            "claude.ai connectors only the second account has had:",
            ", ".join(sorted(second - first)) or "none",
        )
        print(
            "claude.ai connectors it would be without:", ", ".join(sorted(first - second)) or "none"
        )
    stop, note = check(service, folder)
    for x in note:
        print("note:", x)
    for x in stop:
        print("STILL TO DO:", x)
    return 0


def approve() -> int:
    """Ayman's yes, typed by him. See the file header for what this can and cannot enforce."""
    if os.environ.get("CLAUDECODE") or not (sys.stdin.isatty() and sys.stdout.isatty()):
        print(
            "NOT DONE: only Ayman gives this, typing in his own terminal (not an agent, hook or script)"
        )
        return 1
    print("From now on, without asking you again, on whichever Claude account each one runs:")
    for service, home in accounts.HOMES.items():
        print(f"  - {service} starts trusted in {HOME / home}")
    print(
        f"  - the bypass-permissions question no longer stops a move of {', '.join(accounts.BYPASS)} only"
    )
    print("  - an always-on service added later is covered too, once its code has passed review")
    print(f"jarvis-orch: {JARVIS}")
    print(
        "Nothing else: not your home folder, not another folder, no service is switched to bypass mode."
    )
    print(
        "Team homes are trusted at launch already. Take it back with: scripts/claude_account.py revoke-agents"
    )
    try:
        answer = input("Type yes to approve: ")
    except (EOFError, KeyboardInterrupt):
        answer = ""
    if answer.strip() != "yes":
        print("NOT DONE: nothing was written")
        return 1
    file = accounts.approval_file()
    file.parent.mkdir(parents=True, exist_ok=True)
    private_temp(file, f"approved {time.strftime('%Y-%m-%d %H:%M %Z')}\n".encode()).replace(file)
    print("approved")
    return 0


def revoke() -> int:
    accounts.approval_file().unlink(missing_ok=True)
    print("taken back; a folder already trusted stays trusted (Claude Code's own setting)")
    print(f"jarvis-orch: {JARVIS}")
    return 0


def write(service: str, folder: Path | None) -> None:
    file = accounts.path()
    try:
        lines = file.read_text().splitlines()
    except OSError:
        lines = []
    lines = [x for x in lines if x.partition("=")[0].strip() != service]
    if folder is not None:
        lines.append(f"{service}={folder}")
    file.parent.mkdir(parents=True, exist_ok=True)
    new = file.with_suffix(".new")
    new.write_text("".join(x + "\n" for x in lines))
    new.replace(file)


def restart(service: str) -> None:
    if (
        service == "librarian"
    ):  # its old conversation in the folder it goes to is from before: start a fresh one (its state note carries over)
        stamp = CWD[service] / ".conversation-started"
        if stamp.parent.is_dir():
            stamp.write_text("0\n")
    for cmd in RESTART.get(service, []):
        if os.environ.get("CLAUDE_ACCOUNT_NO_RESTART"):
            print("would run:", " ".join(cmd))
        else:
            subprocess.run(cmd, check=False, timeout=120)
    if service == "jarvis-haiku":
        print("the next warm session uses it; the running one finishes its turns")
    if service == "jarvis-nightly":
        print("the next nightly run uses it")


def main(argv: list[str]) -> int:
    idle = "--idle" in argv
    listing = "--list" in argv
    args = [a for a in argv if a not in ("--idle", "--list")]
    cmd, rest = (args[0] if args else ""), args[1:]
    if cmd == "status" and not rest:
        for s in accounts.SERVICES:
            print(f"{s}: {accounts.folder(s) or '~/.claude (default)'}")
        given = accounts.approval_file().read_text().strip() if accounts.approved() else ""
        print(f"agent homes: {given or f'no approval ({APPROVE})'}")
        return 0
    if cmd == "approve-agents" and not rest:
        return approve()
    if cmd == "revoke-agents" and not rest:
        return revoke()
    if (
        cmd not in ("check", "use", "back", "prepare")
        or not rest
        or rest[0] not in accounts.SERVICES
    ):
        print(__doc__)
        return 2
    service = rest[0]
    if cmd in ("use", "back") and service == "jarvis-orch" and not idle:
        print("jarvis-orch moves only while Ayman is not talking to it: add --idle when that is so")
        return 1
    if cmd == "back":
        write(service, None)
        restart(service)
        print(f"{service}: back to ~/.claude")
        return 0
    if len(rest) != 2:
        print(__doc__)
        return 2
    folder = Path(rest[1]).expanduser()
    if not folder.is_absolute() or not accounts._FOLDER.fullmatch(str(folder)):
        print("the folder must be a full path of plain characters")
        return 2
    if cmd == "prepare":
        return prepare(service, folder, listing)
    stop, note = check(service, folder)
    for x in note:
        print("note:", x)
    for x in stop:
        print("NOT READY:", x)
    if stop:
        return 1
    if cmd == "use":
        write(service, None if folder == MAIN else folder)
        restart(service)
        print(f"{service}: now {folder}")
    else:
        print(f"{service}: ready for {folder}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
