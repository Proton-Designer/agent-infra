"""hub-node `team_launch` (docs/80 §4.5): the payload is a run id and nothing else; the command is a constant."""

import json

import pytest

from hub_node.actions import Rejected, plan
from hub_node.client import HubNode
from tests.hub_node.test_client import FakeRunner, home, settings  # noqa: F401  (home is a fixture)

WAKE = "01JABCDEFGHJKMNPQRSTVWXYZ0"
RUN = "01JABCDEFGHJKMNPQRSTVWXYZ9"


def req(**kw):
    base = {"id": WAKE, "action": "team_launch", "target": {"run_id": RUN}}
    return {**base, **kw}


async def test_team_launch_runs_one_constant_command_with_the_run_id_only(home):  # noqa: F811
    runner = FakeRunner()
    node = HubNode(settings(home), lambda: "tok", runner)
    res = await node.execute(req())
    assert res == {"type": "wake_result", "id": WAKE, "ok": True}
    argv, env, cwd, _ = runner.calls[0]
    assert argv == [
        "/opt/homebrew/bin/uv",
        "run",
        "--directory",
        str(home / "repo"),
        "python",
        "-m",
        "hub_teams",
        "run",
        RUN,
    ]
    assert cwd == str(home / "repo") and env["HUB_MACHINE"] == "mini"
    assert "tok" not in json.dumps(env) and set(env) <= {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "LANG",
        "TMPDIR",
        "HUB_MACHINE",
    }


async def test_repeat_of_the_same_wake_is_a_duplicate_not_a_second_launch(home):  # noqa: F811
    runner = FakeRunner()
    node = HubNode(settings(home), lambda: "tok", runner)
    await node.execute(req())
    again = await node.execute(req())
    assert again["ok"] is True and again.get("error") == "duplicate" and len(runner.calls) == 1


@pytest.mark.parametrize(
    "bad,code",
    [
        (req(target={"run_id": RUN, "cwd": "/etc"}), "bad_target"),  # the hub names no path
        (req(target={"run_id": RUN, "model": "opus"}), "bad_target"),
        (req(target={"session_id": RUN}), "bad_target"),
        (req(target={"run_id": "not-a-ulid"}), "bad_run_id"),
        (req(target={"run_id": RUN + "x"}), "bad_run_id"),
        (req(target={"run_id": "01JABCDEFGHJKMNPQRSTVWXY;Z"}), "bad_run_id"),
        (req(target="x"), "bad_target"),
        (req(command="rm -rf /"), "bad_request"),  # unknown key
        (req(id="nope"), "bad_id"),
    ],
)
def test_team_launch_rejects_everything_but_a_run_id(home, bad, code):  # noqa: F811
    s = settings(home)
    with pytest.raises(Rejected) as e:
        plan(bad, s.binaries, lambda *a: None)  # type: ignore[arg-type]
    assert e.value.code == code
