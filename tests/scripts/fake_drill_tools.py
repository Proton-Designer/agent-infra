#!/usr/bin/env python3
"""Fakes for the drill tests: one file, dispatched on argv[0]'s basename (symlink/wrapper names: launchctl, kill, prod, brew).

State lives in the directory $FAKE_DRILL (files):  loaded/<label> (content = pid or empty), pidseq, counts.json,
rebuild.json (what a rebuild will produce), prod_rc (exit code of `status`, with prod_fail_first = N bad calls first),
nokeep (labels that do not come back after kill -9), log (every command, one per line)."""

import json
import os
import sys
from pathlib import Path

D = Path(os.environ["FAKE_DRILL"])


def log(line: str) -> None:
    with open(D / "log", "a") as f:
        f.write(line + "\n")


def next_pid() -> str:
    p = D / "pidseq"
    n = int(p.read_text()) + 1 if p.exists() else 1000
    p.write_text(str(n))
    return str(n)


def launchctl(a: list[str]) -> int:
    log("launchctl " + " ".join(a))
    cmd = a[0]
    if cmd == "print":
        label = a[1].rsplit("/", 1)[1]
        f = D / "loaded" / label
        if not f.exists():
            return 113
        pid = f.read_text().strip()
        print("\tstate = running" if pid else "\tstate = waiting")
        if pid:
            print(f"\tpid = {pid}")
        return 0
    if cmd == "bootout":
        f = D / "loaded" / a[1].rsplit("/", 1)[1]
        if not f.exists():
            return 3
        f.unlink()
        if f.name.endswith(
            "brain-indexer"
        ):  # launchd returns before the process exits: slow_bootout = seconds it lingers
            slow = D / "slow_bootout"
            if slow.exists():
                import subprocess

                subprocess.Popen(
                    ["sh", "-c", f'sleep {slow.read_text().strip()}; rm -f "{D}/indexer_up"'],
                    start_new_session=True,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            else:
                (D / "indexer_up").unlink(missing_ok=True)
        return 0
    if (
        cmd == "kickstart"
    ):  # kickstart -k gui/UID/label: new pid; `kfail_first` N = the first N kickstarts leave Neo4j DOWN
        label = a[-1].rsplit("/", 1)[1]
        f = D / "loaded" / label
        if not f.exists():
            return 113
        f.write_text(next_pid())
        k = D / "kcount"
        n = int(k.read_text()) + 1 if k.exists() else 1
        k.write_text(str(n))
        first = int((D / "kfail_first").read_text()) if (D / "kfail_first").exists() else 0
        down = D / "neo4j_down"
        if n > first:
            down.unlink(missing_ok=True)
        else:
            down.touch()
        return 0
    if cmd == "bootstrap":
        label = Path(a[2]).name.removesuffix(".plist")
        if not Path(a[2]).exists():
            return 5
        bf = D / "bfail" / label  # N = the next N bootstraps of this label fail (EIO / in progress)
        if bf.exists() and int(bf.read_text() or "0") > 0:
            bf.write_text(str(int(bf.read_text()) - 1))
            return 5
        f = D / "loaded" / label
        if f.exists():
            return 5
        (D / "loaded").mkdir(exist_ok=True)
        f.write_text("" if label.endswith("backup") else next_pid())
        if label.endswith("brain-indexer"):
            (D / "indexer_up").touch()
        return 0
    return 2


def kill(a: list[str]) -> int:
    log("kill " + " ".join(a))
    pid = a[-1]
    for f in (D / "loaded").iterdir():
        if f.read_text().strip() == pid:
            nokeep = (D / "nokeep").read_text().split() if (D / "nokeep").exists() else []
            f.write_text("" if f.name in nokeep else next_pid())
            return 0
    return 1


def counts_file() -> Path:
    return D / "counts.json"


def prod(a: list[str]) -> int:
    log("prod " + " ".join(a))
    if a[0] == "status":
        n = D / "prod_calls"
        calls = int(n.read_text()) + 1 if n.exists() else 1
        n.write_text(str(calls))
        first = int((D / "prod_fail_first").read_text()) if (D / "prod_fail_first").exists() else 0
        rc = int((D / "prod_rc").read_text()) if (D / "prod_rc").exists() else 0
        return rc if calls > first else 1
    if a[:2] == ["brain", "auth"]:
        rc = int((D / "auth_rc").read_text()) if (D / "auth_rc").exists() else 0
        if rc:
            print("error: credentials expired", file=sys.stderr)
        return rc
    if a[:2] == ["brain", "counts"]:
        if (D / "neo4j_down").exists():
            return 1
        print(counts_file().read_text().strip())
        return 0
    if a[:2] == ["brain", "wipe"]:
        if (D / "indexer_up").exists():  # the real ops guard: refused while 127.0.0.1:8711 answers
            print("brain: the indexer is running", file=sys.stderr)
            return 1
        if "--yes" not in a:
            return 1
        log("WIPE at " + str(__import__("time").time()))
        counts_file().write_text(
            json.dumps({"notes": 0, "links": 0, "embedded": 0, "suggested": 0})
        )
        return 0
    if a[:2] == ["brain", "rebuild"]:
        if (D / "indexer_up").exists():
            print("brain: the indexer is running", file=sys.stderr)
            return 1
        counts_file().write_text((D / "rebuild.json").read_text())
        return 0
    return 2


def probe(
    a: list[str],
) -> int:  # fake `nc -z` and `curl .../healthz`: the indexer answers iff it is up
    log("probe " + " ".join(a))
    return 0 if (D / "indexer_up").exists() else 1


def brew(a: list[str]) -> int:
    log("brew " + " ".join(a))
    return 0


def tsx(a: list[str]) -> int:
    log("tsx " + " ".join(a))
    if a[:1] == ["ports"]:
        print(
            (D / "ports_out").read_text().strip()
            if (D / "ports_out").exists()
            else "neo4j=off ssh=off vnc=off"
        )
        return 0
    if (
        a[:1] == ["check"]
    ):  # every REQUIRED private forward must be present in ports_now (default: whatever ports_out says)
        now = (
            (D / "ports_now").read_text()
            if (D / "ports_now").exists()
            else (D / "ports_out").read_text()
            if (D / "ports_out").exists()
            else ""
        )
        for flag, key in (
            ("--require-neo4j", "neo4j"),
            ("--require-ssh", "ssh"),
            ("--require-vnc", "vnc"),
        ):
            if flag in a and f"{key}=on" not in now:
                return 4
    return int((D / "ts_rc").read_text()) if (D / "ts_rc").exists() else 0


if __name__ == "__main__":
    name = os.environ["FAKE_ROLE"]
    sys.exit(
        {
            "launchctl": launchctl,
            "kill": kill,
            "prod": prod,
            "brew": brew,
            "tsx": tsx,
            "nc": probe,
            "curl": probe,
        }[name](sys.argv[1:])
    )
