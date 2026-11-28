"""WRITER-ENV: the librarian's brain_write takes its BRAIN_* settings from the services' prod.env."""

from __future__ import annotations

import pytest

from brain import write_mcp
from ops.config import ConfigError
from ops.paths import layout


def site(tmp_path, text: str, mode: int = 0o600) -> dict[str, str]:
    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    f = data / "prod.env"
    f.write_text(text)
    f.chmod(mode)
    return {"HOME": str(tmp_path), "AGENT_INFRA_DATA": str(data)}


def test_brain_keys_come_from_prod_env_and_nothing_else(tmp_path):
    env = site(
        tmp_path,
        "# site\nBRAIN_WRITE_GUARDS=1\nBRAIN_PROPOSALS=1\nBRAIN_ACE=1\nHUB_ROLES=1\nNEO4J_USER=neo4j\n",
    )
    added = write_mcp.load_settings(env)
    assert sorted(added) == [
        "BRAIN_ACE",
        "BRAIN_PROPOSALS",
        "BRAIN_STATE_PATH",
        "BRAIN_WRITE_GUARDS",
    ]
    assert env["BRAIN_WRITE_GUARDS"] == "1" and "HUB_ROLES" not in env and "NEO4J_USER" not in env
    # the services' own proposals.db: beside the indexer's state file
    assert env["BRAIN_STATE_PATH"] == str(layout(env).indexer_db)


def test_the_process_environment_wins(tmp_path):
    env = site(tmp_path, "BRAIN_ACE=1\nBRAIN_STATE_PATH=/elsewhere/x.db\n")
    env |= {"BRAIN_ACE": "0"}
    write_mcp.load_settings(env)
    assert env["BRAIN_ACE"] == "0" and env["BRAIN_STATE_PATH"] == str(layout(env).indexer_db)
    (tmp_path / "b").mkdir()
    env = site(tmp_path / "b", "BRAIN_ACE=1\n")
    env["BRAIN_STATE_PATH"] = "/mine/state.db"
    write_mcp.load_settings(env)
    assert env["BRAIN_STATE_PATH"] == "/mine/state.db"


def test_no_prod_env_changes_nothing(tmp_path):
    env = {"HOME": str(tmp_path), "AGENT_INFRA_DATA": str(tmp_path / "none")}
    before = dict(env)
    assert write_mcp.load_settings(env) == [] and env == before


@pytest.mark.parametrize(
    "text, mode",
    [("BRAIN_API_TOKEN=abc\n", 0o600), ("not a setting\n", 0o600), ("BRAIN_ACE=1\n", 0o666)],
)
def test_a_file_that_cannot_be_trusted_stops_the_writer(tmp_path, monkeypatch, text, mode):
    env = site(tmp_path, text, mode)
    with pytest.raises(ConfigError):
        write_mcp.load_settings(env)
    monkeypatch.setenv("AGENT_INFRA_DATA", env["AGENT_INFRA_DATA"])
    with pytest.raises(SystemExit, match="brain_write not started"):
        write_mcp.main()
