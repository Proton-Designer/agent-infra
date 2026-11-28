"""COMMS-LEFTOVERS: the plugin's hub server stands down only beside one that covers it; otherwise it stays."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hub_channel import standdown
from hub_channel.config import from_env
from hub_channel.server import ChannelServer

ENV = {"HUB_CHANNEL_PLUGIN": "1", "HUB_TOKEN": "t1", "HUB_URL": "http://127.0.0.1:8700"}
MEMBER = {"command": "uv", "args": ["run", "--directory", "/repo", "python", "-m", "hub_channel"],
          "env": {"HUB_URL": "http://127.0.0.1:8700", "HUB_CHANNEL_PUSH": "0", "HUB_TOKEN": "${HUB_TOKEN}"}}  # fmt: skip


def found(
    tmp_path: Path,
    server: dict,
    env: dict | None = None,
    command: str = "claude --resume x --mcp-config {f}",
) -> str:
    f = tmp_path / "a dir" / "mcp.json"  # a path with a space, as `ps` shows it unquoted
    f.parent.mkdir(exist_ok=True)
    f.write_text(json.dumps({"mcpServers": {"hub": server}}))
    chain = {10: (9, "uv run python -m hub_channel"), 9: (1, command.format(f=f))}
    full = {**ENV, "HOME": str(tmp_path), **(env or {})}
    return standdown.other_server(full, pid=10, parents=lambda p: chain[p])


@pytest.mark.parametrize(
    "server,env",
    [
        (MEMBER, {}),
        ({**MEMBER, "env": {"HUB_URL": "http://localhost:8700/"}}, {}),  # inherits the same token
        (MEMBER, {"HUB_TOKEN": ""}),  # both read the session's token file
        (
            {
                "url": "http://127.0.0.1:8700/mcp",
                "headers": {"Authorization": "Bearer ${HUB_TOKEN}"},
            },
            {},
        ),
        ({**MEMBER, "env": {**MEMBER["env"], "HUB_CHANNEL_PUSH": "1"}}, {"HUB_CHANNEL_PUSH": "1"}),
    ],
)
def test_it_stands_down_beside_the_same_hub_and_identity(tmp_path, server, env):
    assert found(tmp_path, server, env) == "--mcp-config"


@pytest.mark.parametrize(
    "server,env",
    [
        ({**MEMBER, "env": {"HUB_URL": "http://127.0.0.1:9999"}}, {}),  # another hub
        ({**MEMBER, "env": {"HUB_TOKEN": "someone-else"}}, {}),  # another identity
        ({**MEMBER, "env": {"HUB_TOKEN_FILE": "/x/token"}}, {}),
        (MEMBER, {"HUB_CHANNEL_PUSH": "1"}),  # we push, it would not
        ({"command": "uv", "args": ["run", "brain"]}, {}),  # not a hub server
        (
            {"url": "http://127.0.0.1:8700/mcp", "headers": {"Authorization": "Bearer ahk_other"}},
            {},
        ),
        (MEMBER, {"HUB_CHANNEL_PLUGIN": ""}),  # only the plugin's copy ever stands down
        (MEMBER, {"HUB_CHANNEL_PLUGIN_TOOLS": "always"}),
    ],
)
def test_when_in_doubt_it_stays(tmp_path, server, env):
    assert found(tmp_path, server, env) == ""


def test_where_it_looks(tmp_path):
    assert (
        found(tmp_path, MEMBER, command="claude --resume x") == ""
    )  # nothing named on the command line
    assert found(tmp_path, MEMBER, command="claude --strict-mcp-config --mcp-config {f}") == ""
    assert (
        found(tmp_path, MEMBER, command="claude --mcp-config {f} --model sonnet") == "--mcp-config"
    )
    home, project = tmp_path / "home", tmp_path / "proj"
    home.mkdir()
    project.mkdir()
    (project / ".mcp.json").write_text(json.dumps({"mcpServers": {"hub": MEMBER}}))
    env = {**ENV, "HOME": str(home), "CLAUDE_PROJECT_DIR": str(project)}
    none = lambda p: (0, "")  # noqa: E731

    def config(**entry):
        (home / ".claude.json").write_text(json.dumps(entry))
        return standdown.other_server(env, pid=10, parents=none)

    assert config() == ""  # a project .mcp.json nobody approved is not loaded by Claude
    assert (
        config(projects={str(project): {"enabledMcpjsonServers": ["hub"]}})
        == "this project's .mcp.json"
    )
    assert config(mcpServers={"hub": MEMBER}) == "your user configuration"

    def broken(p):
        raise OSError("no ps")

    assert standdown.other_server(env | {"CLAUDE_PROJECT_DIR": ""}, pid=10, parents=broken) == ""


async def test_stood_down_it_offers_nothing_and_never_asks_the_hub():
    out: list[dict] = []

    async def write(m):
        out.append(m)

    s = ChannelServer(object(), from_env({"HUB_CHANNEL_PUSH": "1"}), write, "--mcp-config")  # type: ignore[arg-type]
    for i, (method, params) in enumerate(
        (("initialize", {}), ("tools/list", {}), ("tools/call", {"name": "send", "arguments": {}}))
    ):
        await s.handle({"jsonrpc": "2.0", "id": i, "method": method, "params": params})
    init, tools, call = (m["result"] for m in out)
    assert "use that server" in init["instructions"] and len(init["instructions"]) < 200
    assert (
        "experimental" not in init["capabilities"]
        and tools == {"tools": []}
        and call["isError"] is True
    )
    assert "t1" not in json.dumps(out)
