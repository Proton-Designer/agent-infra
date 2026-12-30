"""The test environment ignores a developer's shell variables and `.env` file."""

import os
import re
import socket
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from brain.config import BrainSettings
from brain.mcp.config import BrainMcpSettings
from hub.config import Settings
from ops import health
from tests.no_live.sitecustomize import LIVE_PORTS


def test_a_dotenv_in_the_working_directory_is_ignored(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text(
        "BRAIN_NEO4J_PASSWORD_FILE=/nonexistent/secret\nBRAIN_ROOT_FOLDER_ID=from-dotenv\n"
        "HUB_PORT=9999\nHUB_DB_PATH=/etc/should-not-be-used.db\n"
    )
    monkeypatch.chdir(tmp_path)
    assert BrainSettings().root_folder_id == "" and BrainSettings().neo4j_password_file == ""
    assert BrainSettings().neo4j_secret() == ""
    assert Settings().port == 8700 and Settings().db_path == "data/hub.db"


def test_prefixed_variables_are_cleared_but_live_test_variables_survive():
    assert not [
        k
        for k in os.environ
        if (
            k.startswith(("HUB_", "BRAIN_"))
            and k not in ("BRAIN_GOOGLE_SA_KEY_FILE", "HUB_MESSAGES_WISH")
        )
        or (k.startswith("NEO4J_") and not k.startswith("NEO4J_TEST_"))
    ]  # the SA key path is pointed at a missing file so a real key is never picked up
    # and what he ticked is written into the test's own folder, never over the real file in his home
    assert not os.environ["HUB_MESSAGES_WISH"].startswith(os.path.expanduser("~/Library"))
    assert os.environ["BRAIN_GOOGLE_SA_KEY_FILE"].startswith("/nonexistent/")


def test_a_test_can_still_set_what_it_needs(monkeypatch):
    monkeypatch.setenv("BRAIN_ROOT_FOLDER_ID", "set-by-the-test")
    assert BrainSettings().root_folder_id == "set-by-the-test"
    with pytest.raises(Exception):  # noqa: B017
        Settings(host="0.0.0.0")


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
@pytest.mark.parametrize("port", sorted(LIVE_PORTS))
def test_no_test_reaches_a_service_that_runs_on_this_machine(host, port):
    if os.environ.get("NEO4J_TEST_URI", "").endswith(f":{port}"):
        pytest.skip("a disposable database is on this port")
    with pytest.raises(ConnectionRefusedError, match="a live service"):
        socket.create_connection((host, port), timeout=2)


async def test_an_http_client_is_refused_the_same_way():
    async with httpx.AsyncClient(trust_env=False) as c:
        with pytest.raises(httpx.ConnectError):
            await c.get("http://127.0.0.1:8710/healthz")


def test_the_closed_ports_are_those_the_settings_name():
    """A new service gets its port here, or this fails."""
    named = {p for ports in health.SERVICE_PORTS.values() for p in ports} | {health.NEO4J[1]}
    for settings in (Settings, BrainSettings, BrainMcpSettings):
        for f in settings.model_fields.values():
            named |= {int(p) for p in re.findall(r"(?:127\.0\.0\.1|localhost):(\d+)", str(f.default))}  # fmt: skip
    assert named | {Settings().port, Settings().public_port} <= LIVE_PORTS


def test_a_python_that_a_test_starts_is_closed_the_same_way():
    ask = "import socket; socket.create_connection(('127.0.0.1', 8700), 2)"
    r = subprocess.run(
        [sys.executable, "-c", ask],
        env={**os.environ, "PYTHONPATH": str(Path(__file__).parent / "no_live")},
        capture_output=True,
        text=True,
    )
    assert "a live service: closed to tests" in r.stderr


def test_no_test_sees_the_real_agent_job_queue(tmp_path):
    from hub_teams import jobs

    assert jobs.state_dir().is_relative_to(tmp_path)
