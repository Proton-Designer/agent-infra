"""foundry: small hand-written scripts that replace a repeated run of tool calls (SCRIPTS P1).

One folder per script: run.py (JSON on stdin, one JSON object on stdout), manifest.yaml (name, description = when to use it,
input and output JSON schema, success_check = the output field that must be true, side_effect, owner, timeout_s), tests/.

    foundry list                          names and one-liners, the same bytes every time
    foundry run <name> --json '{...}'     input checked, hash checked, run with a timeout, output and success checked, logged
    foundry approve <name>                records the folder's content hash (Ayman or a team lead)

A script runs only while its folder's hash is the approved one: change one byte and it is refused until approved again. The
approval file is a file on this machine, written by a command that checks who asks; it stops a script that changed from
running unnoticed, it is not a wall against a process that sets out to forge it."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import jsonschema
import yaml

REPO = Path(__file__).resolve().parent.parent
SIDE_EFFECTS = ("read", "local_write", "external_write", "irreversible")
NAME = re.compile(r"[a-z][a-z0-9-]{0,40}")
MAX_OUTPUT = 20_000


class Refused(Exception):
    pass


def scripts_dir() -> Path:
    return Path(os.environ.get("FOUNDRY_SCRIPTS") or REPO / "foundry")


def state_dir() -> Path:
    from ops.paths import layout

    return Path(os.environ.get("FOUNDRY_STATE") or layout().data / "foundry")


def names() -> list[str]:
    return sorted(
        p.parent.name
        for p in scripts_dir().glob("*/manifest.yaml")
        if NAME.fullmatch(p.parent.name)
    )


def manifest(name: str) -> dict[str, Any]:
    if name not in names():
        raise Refused(f"no script called {name!r} (foundry list)")
    got = yaml.safe_load((scripts_dir() / name / "manifest.yaml").read_text())
    needed = ("name", "description", "input", "output", "success_check", "side_effect", "owner")
    if not isinstance(got, dict) or any(k not in got for k in needed):
        raise Refused(f"{name}: manifest.yaml needs {', '.join(needed)}")
    if got["name"] != name or got["side_effect"] not in SIDE_EFFECTS:
        raise Refused(f"{name}: manifest name or side_effect is wrong")
    return got


def digest(name: str) -> str:
    """sha256 of every file in the script's folder (names and bytes), bytecode apart."""
    folder = scripts_dir() / name
    h = hashlib.sha256()
    for path in sorted(p for p in folder.rglob("*") if p.is_file() or p.is_symlink()):
        rel = path.relative_to(folder).as_posix()
        if "__pycache__" in rel.split("/") or rel.endswith(".pyc"):
            continue
        data = os.readlink(path).encode() if path.is_symlink() else path.read_bytes()
        h.update(f"{rel}\0{len(data)}\0".encode() + data)
    return h.hexdigest()


def approvals() -> dict[str, dict[str, str]]:
    try:
        got = json.loads((state_dir() / "approvals.json").read_text())
    except (OSError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


def may_approve(hub: Any) -> str:
    """The caller's id when it is Ayman or the lead of a team (the hub says who the token is); else Refused."""
    me = hub.me()
    if me["agent_id"] == "ayman" and me["kind"] == "human":
        return me["agent_id"]
    if any(t.get("lead_agent_id") == me["agent_id"] for t in hub.teams()):
        return me["agent_id"]
    raise Refused(f"only Ayman or a team lead approves a script; you are {me['agent_id']}")


def approve(name: str, by: str) -> str:
    manifest(name)
    value = digest(name)
    kept = approvals()
    kept[name] = {"hash": value, "by": by, "at": datetime.now(UTC).isoformat(timespec="seconds")}
    state_dir().mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = state_dir() / "approvals.tmp"
    tmp.write_text(json.dumps(kept, indent=1, sort_keys=True) + "\n")
    os.replace(tmp, state_dir() / "approvals.json")
    return value


def _check(value: Any, schema: dict[str, Any], what: str) -> None:
    try:
        jsonschema.validate(value, schema)
    except jsonschema.ValidationError as e:
        where = "/".join(str(p) for p in e.absolute_path) or "(top)"
        raise Refused(f"{what} at {where}: {e.message[:200]}") from None


def run(name: str, given: dict[str, Any]) -> dict[str, Any]:
    spec = manifest(name)
    _check(given, spec["input"], "input")
    value = digest(name)
    if (approvals().get(name) or {}).get("hash") != value:
        raise Refused(
            f"{name} is not approved as it is now: a lead or Ayman runs `foundry approve {name}`"
        )
    started, code, ok, why = time.monotonic(), None, False, ""
    try:
        env = {**os.environ, "PYTHONPATH": str(REPO), "PYTHONDONTWRITEBYTECODE": "1"}
        try:
            done = subprocess.run(
                [sys.executable, str(scripts_dir() / name / "run.py")],
                input=json.dumps(given), capture_output=True, text=True, env=env,
                timeout=float(spec.get("timeout_s", 60)), check=False,
            )  # fmt: skip
        except subprocess.TimeoutExpired:
            raise Refused(f"{name}: no answer within {spec.get('timeout_s', 60)} s") from None
        code = done.returncode
        if code:
            last = (done.stderr.strip().splitlines() or ["no message"])[-1]
            raise Refused(f"{name} failed (exit {code}): {last[:300]}")
        try:
            out = json.loads(done.stdout[:MAX_OUTPUT])
        except ValueError:
            raise Refused(
                f"{name}: the answer is not one JSON object of at most {MAX_OUTPUT} characters"
            ) from None
        _check(out, spec["output"], "output")
        ok = bool(out.get(spec["success_check"]))
        return {"ok": ok, "output": out}
    except Refused as e:
        why = str(e)
        raise
    finally:
        entry = {
            "at": datetime.now(UTC).isoformat(timespec="seconds"), "script": name, "hash": value[:12],
            "seconds": round(time.monotonic() - started, 2), "exit": code, "ok": ok,
            "est_tokens_saved": spec.get("est_tokens_saved", 0) if ok else 0, **({"why": why[:300]} if why else {}),
        }  # fmt: skip
        state_dir().mkdir(parents=True, exist_ok=True, mode=0o700)
        with (state_dir() / "runs.jsonl").open("a") as log:
            log.write(json.dumps(entry) + "\n")
