"""CHANNELS-FOR-TEAM: beside a member's own hub server that does not push, the plugin's copy offers no tools and only pushes."""

from hub_channel import standdown
from hub_channel.config import from_env
from hub_channel.server import ChannelServer
from tests.hub_channel.test_standdown import ENV, MEMBER

PUSH = {**ENV, "HUB_CHANNEL_PUSH": "1"}


def chain(
    tmp_path, server, command="claude --channels plugin:agent-hub@agent-infra --mcp-config {f}"
):
    f = tmp_path / "mcp.json"
    f.write_text(__import__("json").dumps({"mcpServers": {"hub": server}}))
    procs = {10: (9, "uv run python -m hub_channel"), 9: (1, command.format(f=f))}
    return lambda p: procs[p]


def ask(tmp_path, server, env=PUSH):
    env = {**env, "HOME": str(tmp_path)}
    parents = chain(tmp_path, server)
    return (
        standdown.other_server(env, pid=10, parents=parents),
        standdown.tools_elsewhere(env, pid=10, parents=parents),
    )


def test_the_three_answers(tmp_path):
    assert ask(tmp_path, MEMBER) == ("", "--mcp-config")  # their tools, our channel
    pushing = {**MEMBER, "env": {**MEMBER["env"], "HUB_CHANNEL_PUSH": "1"}}
    assert ask(tmp_path, pushing) == ("--mcp-config", "")  # they push: nothing is left for us
    assert ask(tmp_path, MEMBER, ENV) == ("--mcp-config", "")  # no push asked: stand down, as ever
    other = {**MEMBER, "env": {**MEMBER["env"], "HUB_TOKEN": "someone-else"}}
    assert ask(tmp_path, other) == ("", "")  # another identity covers nothing


async def test_push_only_declares_the_channel_and_no_tools():
    out: list[dict] = []

    async def write(m):
        out.append(m)

    env = {"HUB_CHANNEL_PUSH": "1", "HUB_CHANNEL_WAIT_S": "1"}
    s = ChannelServer(object(), from_env(env), write, "", "--mcp-config")  # type: ignore[arg-type]
    for i, (method, params) in enumerate(
        (("initialize", {}), ("tools/list", {}), ("tools/call", {"name": "send", "arguments": {}}))
    ):
        await s.handle({"jsonrpc": "2.0", "id": i, "method": method, "params": params})
    init, tools, call = (m["result"] for m in out)
    assert (
        "claude/channel" in init["capabilities"]["experimental"]
        and init["capabilities"]["tools"] == {}
    )
    assert "use that server" in init["instructions"] and "<channel source=" in init["instructions"]
    assert tools == {"tools": []} and call["isError"] is True
