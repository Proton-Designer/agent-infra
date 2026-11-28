"""COMMS-LEFTOVERS: the plugin's hub server stands down only beside one that covers it; otherwise it stays."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hub_channel import standdown
from hub_channel.config import from_env
from hub_channel.server import ChannelServer

ENV = {"HUB_CHANNEL_PLUGIN": "1", "HUB_TOKEN": "t1", "HUB_URL": "http://127.0.0.1:8700"}
REPO = str(Path(__file__).resolve().parents[2])
MEMBER = {"command": "uv", "args": ["run", "--directory", REPO, "python", "-m", "hub_channel"],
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
    assert (
        found(tmp_path, MEMBER, command="/h/.local/share/claude/versions/2.1.9 --mcp-config {f}")
        == "--mcp-config"
    )
    assert (
        found(tmp_path, MEMBER, command="python something.py --mcp-config {f}") == ""
    )  # not a Claude

    def broken(p):
        raise OSError("no ps")

    assert standdown.other_server({**ENV, "HOME": str(tmp_path)}, pid=10, parents=broken) == ""


def test_an_agent_sdk_claude_inside_a_claude_ends_the_walk_too(tmp_path):
    f = tmp_path / "outer.json"
    f.write_text(json.dumps({"mcpServers": {"hub": MEMBER}}))
    inner = "node /p/node_modules/@anthropic-ai/claude-agent-sdk/cli.js --output-format stream-json"
    chain = {
        10: (9, "uv run python -m hub_channel"),
        9: (8, inner),
        8: (1, f"claude --mcp-config {f}"),
    }
    assert chain_of(tmp_path, chain) == ""


@pytest.mark.parametrize("flag", ["--directory", "--project"])
def test_a_checkout_named_with_an_equals_sign_is_looked_for_too(tmp_path, flag):
    def server(path):
        return {**MEMBER, "args": ["run", f"{flag}={path}", "python", "-m", "hub_channel"]}

    assert found(tmp_path, server(REPO)) == "--mcp-config"
    assert found(tmp_path, server(tmp_path / "gone")) == ""
    assert found(tmp_path, server("")) == ""


def chain_of(tmp_path, chain: dict, env: dict | None = None) -> str:
    return standdown.other_server(
        {**ENV, "HOME": str(tmp_path), **(env or {})}, pid=10, parents=lambda p: chain[p]
    )


def test_a_claude_inside_another_claude_keeps_its_tools(tmp_path):
    """eng2 probe 1: `claude -p` run from a member's shell has no --mcp-config of its own."""
    f = tmp_path / "mcp.json"
    f.write_text(json.dumps({"mcpServers": {"hub": MEMBER}}))
    chain = {
        10: (9, "uv run python -m hub_channel"),
        9: (8, "claude -p do-it"),
        8: (7, "/bin/zsh -c x"),
        7: (1, f"claude --mcp-config {f}"),
    }
    assert chain_of(tmp_path, chain) == ""
    assert chain_of(tmp_path, {**chain, 9: (8, f"claude -p --mcp-config {f}")}) == "--mcp-config"


@pytest.mark.parametrize("key", ["disabledMcpServers", "disabledMcpjsonServers"])
def test_a_server_that_is_switched_off_does_not_count(tmp_path, key):
    """eng2 probe 2."""
    (tmp_path / ".claude.json").write_text(
        json.dumps({"projects": {"/some/dir": {key: ["hub"], "enableAllProjectMcpServers": True}}})
    )
    assert found(tmp_path, MEMBER) == ""
    (tmp_path / ".claude.json").write_text(
        json.dumps({"projects": {"/some/dir": {key: ["other"]}}})
    )
    assert found(tmp_path, MEMBER) == "--mcp-config"


def test_configuration_elsewhere_is_not_believed_and_the_later_file_of_a_name_wins(tmp_path):
    (tmp_path / ".claude.json").write_text(json.dumps({"mcpServers": {"hub": MEMBER}}))
    project = tmp_path / "proj"
    project.mkdir()
    (project / ".mcp.json").write_text(json.dumps({"mcpServers": {"hub": MEMBER}}))
    chain = {10: (9, "uv run"), 9: (1, "claude --resume x")}
    assert chain_of(tmp_path, chain, {"CLAUDE_PROJECT_DIR": str(project)}) == ""
    a, b = tmp_path / "a.json", tmp_path / "b.json"
    a.write_text(json.dumps({"mcpServers": {"hub": MEMBER}}))
    b.write_text(
        json.dumps({"mcpServers": {"hub": {**MEMBER, "env": {"HUB_URL": "http://127.0.0.1:9999"}}}})
    )
    assert chain_of(tmp_path, {10: (9, "uv run"), 9: (1, f"claude --mcp-config {a} {b}")}) == ""
    assert (
        chain_of(tmp_path, {10: (9, "uv run"), 9: (1, f"claude --mcp-config {b} {a}")})
        == "--mcp-config"
    )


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
