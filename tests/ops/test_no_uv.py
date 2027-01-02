"""START-CHAIN I9: hub-node and team-supervisor stop starting through uv, without losing what uv gave them."""

from __future__ import annotations

import plistlib
import sys
from pathlib import Path

import pytest

from ops.__main__ import main
from ops.render import without_uv


def plist(args: list[str], folder: Path, path: str = "/opt/x/bin:/usr/bin") -> bytes:
    return plistlib.dumps(
        {"Label": "com.agent-infra.x", "ProgramArguments": args, "WorkingDirectory": str(folder),
         "EnvironmentVariables": {"PATH": path, "HUB_MACHINE": "mini"}, "KeepAlive": True}
    )  # fmt: skip


def node(folder: Path) -> bytes:
    return plist(["/opt/homebrew/bin/uv", "run", "--frozen", "--no-dev", "python", "-m", "hub_node"], folder)  # fmt: skip


def test_both_shapes_become_the_release_s_own_python_and_keep_the_environment(tmp_path):
    folder = tmp_path / "Application Support" / "deploy"
    supervisor = plist(["/opt/homebrew/bin/uv", "run", "--frozen", "--no-dev", "--directory", str(folder), "python", "-m", "hub_teams", "supervise"], folder)  # fmt: skip
    for data, tail in ((node(folder), ["-m", "hub_node"]), (supervisor, ["-m", "hub_teams", "supervise"])):  # fmt: skip
        got = without_uv(data)
        assert got is not None
        new = plistlib.loads(got[0])
        assert new["ProgramArguments"] == [str(folder / ".venv/bin/python"), *tail]
        env = new["EnvironmentVariables"]
        assert env["PATH"] == f"{folder}/.venv/bin:/opt/x/bin:/usr/bin"
        assert env["VIRTUAL_ENV"] == str(folder / ".venv") and env["HUB_MACHINE"] == "mini"
        assert new["KeepAlive"] is True and new["Label"] == "com.agent-infra.x"
        assert without_uv(got[0]) is None  # once is enough


@pytest.mark.parametrize("args", [
    ["/opt/homebrew/bin/uv", "run", "python", "-m", "something_else"],
    ["/x/.venv/bin/python", "-m", "hub_node"],
    ["/bin/bash", "librarian.sh"],
])  # fmt: skip
def test_anything_else_is_left_alone(tmp_path, args):
    assert without_uv(plist(args, tmp_path)) is None
    assert without_uv(b"not a plist") is None


def venv(folder: Path, body: str) -> None:
    python = folder / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text(f"#!/bin/sh\n{body}\n")
    python.chmod(0o755)


@pytest.mark.parametrize("body, written", [(f'exec "{sys.executable}" -c "pass"', True), ('test "$2" != "import hub_node.__main__"', False), ("exit 1", False), (None, False)])  # fmt: skip
def test_the_file_is_rewritten_only_when_that_python_can_import_the_service(
    tmp_path, capsys, body, written
):
    if body is not None:
        venv(tmp_path, body)
    file = tmp_path / "com.agent-infra.hub-node.plist"
    before = node(tmp_path)
    file.write_bytes(before)
    assert main(["no-uv", str(file)]) == (0 if written else 1)
    assert (file.read_bytes() != before) is written
    assert ("starts without uv" in capsys.readouterr().out) is written
    assert not list(tmp_path.glob("*.new"))
